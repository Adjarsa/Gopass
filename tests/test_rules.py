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
        assert far["credits"] == 8 and far["left"] == 2 and far["refundable"] is True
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
        with client() as manager, client() as admin:        # un studio ou l'administration n'achète pas de formule
            login(manager, "studio@test.dz"); login(admin, "admin@test.dz")
            for other in (manager, admin):
                r2 = other.post("/api/payments/checkout", json={"plan_id": plan["id"]})
                assert r2.status_code == 403 and r2.json()["detail"] == "forbidden"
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


APPLY = {"kind": "studio", "contact_name": "Lina B.", "phone": "0550 12 34 56", "address": "12 rue des Frères, Centre"}


def test_application_approval_and_password_change():
    with client() as admin, client() as visitor, client() as manager:
        login(admin, "admin@test.dz")
        r = visitor.post("/api/applications", json=dict(APPLY, name="Studio Zen", city="Annaba", email="Zen@Studio.dz", disciplines="yoga, pilates"))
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
        visitor.post("/api/applications", json=dict(APPLY, name="Doublon", city="Oran", email="zen@studio.dz", disciplines="boxe"))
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


def _member(c, email, plan_credits=True):
    r = c.post("/api/auth/register", json={"name": email.split("@")[0].title(), "email": email, "password": "motdepasse1"})
    assert r.status_code == 200, r.text
    return r.json()


def test_waitlist_favorites_reviews_and_more(monkeypatch):
    sent = []
    monkeypatch.setattr(logic, "send_mail", lambda to, kind, lang, **v: sent.append((to, kind)))
    with client() as admin, client() as a, client() as b, client() as c, client() as manager:
        login(admin, "admin@test.dz")
        # --- un studio neuf avec une séance d'une seule place, dans 3 jours
        r = admin.post("/api/admin/studios", json={"name": "Studio File", "city": "Alger", "area": "Hydra", "description": "",
                                                    "manager_name": "Gérante", "manager_email": "file@test.dz", "manager_password": "motdepasse1"})
        assert r.status_code == 200, r.text
        login(manager, "file@test.dz")
        day = (core.now_local() + timedelta(days=3)).strftime("%Y-%m-%d")
        cls = {"title": "Reformer solo", "discipline": "pilates", "time": "10:00", "duration": 50, "capacity": 4, "spots": 1,
               "reference_price": 800, "date": day}
        assert manager.post("/api/studio/sessions", json=cls).status_code == 200
        plan_id = admin.get("/api/plans").json()[0]["id"]
        for cl, mail in ((a, "wa@test.dz"), (b, "wb@test.dz"), (c, "wc@test.dz")):
            _member(cl, mail)
            assert admin.post("/api/admin/payments/cash", json={"email": mail, "plan_id": plan_id}).status_code == 200
        sess = [s for s in a.get("/api/sessions").json() if s["title"] == "Reformer solo"][0]
        sid, studio_id = sess["id"], sess["studio_id"]
        assert sess["wait"] == 0 and sess["wait_open"] is True
        # --- liste d'attente : interdite tant qu'il reste une place, puis dans l'ordre d'arrivée
        assert a.post(f"/api/sessions/{sid}/waitlist").status_code == 400            # pas complet
        me_a = a.post("/api/bookings", json={"session_id": sid}).json()
        assert b.post("/api/bookings", json={"session_id": sid}).status_code == 400  # complet
        assert a.post(f"/api/sessions/{sid}/waitlist").status_code == 400            # déjà inscrit
        assert b.post(f"/api/sessions/{sid}/waitlist").json()["waitlist"][0]["position"] == 1
        assert c.post(f"/api/sessions/{sid}/waitlist").json()["waitlist"][0]["position"] == 2
        assert b.post(f"/api/sessions/{sid}/waitlist").status_code == 200            # deux fois : sans effet
        assert [s for s in c.get("/api/sessions").json() if s["id"] == sid][0]["wait"] == 2
        dash = [s for s in manager.get("/api/studio/dashboard").json()["sessions"] if s["id"] == sid][0]
        assert dash["waiting"] == 2 and dash["people"] == [{"name": "Wa", "here": False}]
        # --- A annule : B obtient la place, est débité et prévenu ; C passe premier
        credits_b = b.get("/api/me").json()["credits"]
        booking_a = [x for x in me_a["bookings"] if x["upcoming"]][0]
        assert a.post(f"/api/bookings/{booking_a['id']}/cancel").status_code == 200
        me_b = b.get("/api/me").json()
        assert me_b["credits"] == credits_b - sess["credits"] and me_b["waitlist"] == []
        assert [x["title"] for x in me_b["bookings"] if x["upcoming"]] == ["Reformer solo"]
        assert ("wb@test.dz", "wait_ok") in sent
        assert c.get("/api/me").json()["waitlist"][0]["position"] == 1
        # --- le studio ouvre une place de plus : C l'obtient ; quitter la liste est possible
        slot = {"spots": 2}
        assert manager.patch(f"/api/studio/sessions/{sid}", json=slot).status_code == 200
        assert [x["title"] for x in c.get("/api/me").json()["bookings"] if x["upcoming"]] == ["Reformer solo"]
        assert a.post(f"/api/sessions/{sid}/waitlist").status_code == 200
        assert a.delete(f"/api/sessions/{sid}/waitlist").json()["waitlist"] == []
        # --- favoris
        assert a.post(f"/api/studios/{studio_id}/favorite", json={"on": True}).json()["favorites"] == [studio_id]
        assert a.post(f"/api/studios/{studio_id}/favorite", json={"on": True}).json()["favorites"] == [studio_id]
        assert a.post(f"/api/studios/{studio_id}/favorite", json={"on": False}).json()["favorites"] == []
        assert manager.post(f"/api/studios/{studio_id}/favorite", json={"on": True}).status_code == 403
        # --- calendrier : seulement sa propre réservation
        bk_b = [x for x in me_b["bookings"] if x["upcoming"]][0]
        ics = b.get(f"/api/bookings/{bk_b['id']}/calendar.ics")
        assert ics.status_code == 200 and "BEGIN:VEVENT" in ics.text and "SUMMARY:Reformer solo" in ics.text and bk_b["code"] in ics.text
        assert a.get(f"/api/bookings/{bk_b['id']}/calendar.ics").status_code == 404
        # --- avis : seulement après une arrivée validée, une fois par réservation
        assert b.post("/api/reviews", json={"booking_id": bk_b["id"], "rating": 5, "comment": "Top"}).status_code == 403
        with core.SessionLocal() as db:
            row = db.get(core.Booking, bk_b["id"]); row.status = "attended"; db.commit()
        assert [x for x in b.get("/api/me").json()["bookings"] if x["id"] == bk_b["id"]][0]["can_review"] is True
        assert b.post("/api/reviews", json={"booking_id": bk_b["id"], "rating": 6}).status_code == 422
        assert c.post("/api/reviews", json={"booking_id": bk_b["id"], "rating": 4}).status_code == 403       # pas la sienne
        assert b.post("/api/reviews", json={"booking_id": bk_b["id"], "rating": 4, "comment": "Très bon accueil"}).status_code == 200
        assert b.post("/api/reviews", json={"booking_id": bk_b["id"], "rating": 1}).status_code == 400
        detail = a.get(f"/api/studios/{studio_id}").json()
        assert detail["rating"] == 4.0 and detail["reviews"] == 1 and detail["review_list"][0]["name"] == "Wb"
        assert "email" not in detail["review_list"][0]
        rid = admin.get("/api/admin/reviews").json()[0]["id"]
        assert b.delete(f"/api/admin/reviews/{rid}").status_code == 403
        assert admin.delete(f"/api/admin/reviews/{rid}").status_code == 200
        assert a.get(f"/api/studios/{studio_id}").json()["reviews"] == 0
        # --- photo : type et taille contrôlés, réservée au gérant
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 2000
        assert a.put("/api/studio/photo", content=jpeg, headers={"content-type": "image/jpeg"}).status_code == 403
        assert manager.put("/api/studio/photo", content=b"<svg></svg>", headers={"content-type": "image/svg+xml"}).status_code == 422
        assert manager.put("/api/studio/photo", content=b"GIF89a....", headers={"content-type": "image/jpeg"}).status_code == 422
        assert manager.put("/api/studio/photo", content=jpeg + b"0" * 800_000, headers={"content-type": "image/jpeg"}).status_code == 422
        assert manager.put("/api/studio/photo", content=jpeg, headers={"content-type": "image/jpeg"}).status_code == 200
        url = [s for s in a.get("/api/studios").json() if s["id"] == studio_id][0]["photo"]
        got = a.get(url)
        assert got.status_code == 200 and got.content == jpeg and got.headers["content-type"] == "image/jpeg"
        # --- fiche : adresse et position
        prof = {"area": "Hydra", "description": "Reformer en petit groupe.", "address": "12 rue des Pins", "lat": 36.74, "lng": 3.04}
        assert manager.put("/api/studio/profile", json=dict(prof, lat=120)).status_code == 422
        assert manager.put("/api/studio/profile", json=prof).status_code == 200
        st = [s for s in a.get("/api/studios").json() if s["id"] == studio_id][0]
        assert st["address"] == "12 rue des Pins" and st["lat"] == 36.74 and st["desc"] == "Reformer en petit groupe."


def test_referral(monkeypatch):
    with client() as admin, client() as godmother, client() as friend, client() as other:
        login(admin, "admin@test.dz")
        plan_id = admin.get("/api/plans").json()[0]["id"]
        # --- fermé par défaut
        me = _member(godmother, "marraine@test.dz")
        assert "referral" not in me and admin.get("/api/config").json()["referral_credits"] == 0
        monkeypatch.setattr(core.settings, "referral_credits", 3)
        code = godmother.get("/api/me").json()["referral"]["code"]
        assert godmother.get("/api/me").json()["referral"]["code"] == code     # stable
        r = friend.post("/api/auth/register", json={"name": "Amie", "email": "amie@test.dz", "password": "motdepasse1", "ref": code.lower()})
        assert r.status_code == 200 and r.json()["credits"] == 0                # rien avant le premier paiement
        assert other.post("/api/auth/register", json={"name": "X", "email": "x@test.dz", "password": "motdepasse1", "ref": "FAUX123"}).status_code == 200
        credits = admin.get("/api/plans").json()[0]["credits"]
        assert admin.post("/api/admin/payments/cash", json={"email": "amie@test.dz", "plan_id": plan_id}).status_code == 200
        assert friend.get("/api/me").json()["credits"] == credits + 3
        assert godmother.get("/api/me").json()["credits"] == 3
        # --- une seule fois
        assert admin.post("/api/admin/payments/cash", json={"email": "amie@test.dz", "plan_id": plan_id}).status_code == 200
        assert godmother.get("/api/me").json()["credits"] == 3
        assert admin.post("/api/admin/payments/cash", json={"email": "x@test.dz", "plan_id": plan_id}).status_code == 200
        assert other.get("/api/me").json()["credits"] == credits


def test_push_notifications(monkeypatch):
    from app import push
    sent = []
    with client() as admin, client() as a, client() as stranger, client() as manager:
        login(admin, "admin@test.dz")
        _member(a, "push@test.dz")
        plan_id = admin.get("/api/plans").json()[0]["id"]
        assert admin.post("/api/admin/payments/cash", json={"email": "push@test.dz", "plan_id": plan_id}).status_code == 200
        token = "fcm-token-" + "x" * 40
        # --- sans Firebase configuré : rien ne part, rien ne casse
        assert admin.get("/api/config").json()["push"] is False
        assert stranger.post("/api/push/token", json={"token": token}).status_code == 401
        assert a.post("/api/push/token", json={"token": token, "platform": "android"}).status_code == 200
        uid = a.get("/api/me").json()["id"]
        assert push.notify(uid, "reminder", title="Yoga", time="18:30", studio="Zen") == 0
        # --- Firebase configuré (envoi simulé)
        monkeypatch.setattr(core.settings, "firebase_service_account", '{"project_id": "p"}')
        results = {"default": "ok"}
        monkeypatch.setattr(push, "deliver", lambda tok, title, body, route: (sent.append((tok, title, body, route)), results.get(tok, "ok"))[1])
        assert admin.get("/api/config").json()["push"] is True
        assert push.notify(uid, "reminder", title="Yoga", time="18:30", studio="Zen") == 1
        assert sent[-1] == (token, "C'est bientôt l'heure", "Yoga à 18:30, Zen. Pensez à votre QR code.", "compte")
        # --- rappel avant un cours : une seule fois
        login(manager, "file@test.dz")
        start = core.now_local() + timedelta(hours=1)
        with core.SessionLocal() as db:
            studio_id = db.scalar(select(core.User.studio_id).where(core.User.email == "file@test.dz"))
            s = core.ClassSession(studio_id=studio_id, discipline="yoga", title="Yoga du soir", starts_at=start, duration=60,
                                  capacity=5, gopass_spots=5, reference_price=400, credits=1)
            db.add(s); db.commit(); sid = s.id
        assert a.post("/api/bookings", json={"session_id": sid}).status_code == 200
        sent.clear()
        assert push.send_due() >= 1 and [x for x in sent if x[1] == "C'est bientôt l'heure" and "Yoga du soir" in x[2]]
        sent.clear()
        push.send_due()
        assert not [x for x in sent if "Yoga du soir" in x[2]]
        # --- annulation par le studio : notification ; jeton périmé : supprimé
        results[token] = "gone"
        sent.clear()
        assert manager.post(f"/api/studio/sessions/{sid}/cancel").status_code == 200
        assert [x for x in sent if x[1] == "Séance annulée"]
        with core.SessionLocal() as db:
            assert db.scalar(select(core.DeviceToken.id).where(core.DeviceToken.token == token)) is None
        # --- un appareil ne reçoit que pour le dernier compte connecté ; la déconnexion le détache
        results.clear()
        assert a.post("/api/push/token", json={"token": token}).status_code == 200
        assert admin.post("/api/push/token", json={"token": token}).status_code == 200
        assert push.notify(uid, "reminder", title="Yoga", time="18:30", studio="Zen") == 0
        assert a.request("DELETE", "/api/push/token", json={"token": token}).status_code == 200      # pas le sien : sans effet
        assert admin.request("DELETE", "/api/push/token", json={"token": token}).status_code == 200
        with core.SessionLocal() as db:
            assert db.scalar(select(core.DeviceToken.id).where(core.DeviceToken.token == token)) is None


def test_price_guides():
    with client() as admin, client() as manager:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        cfg = manager.get("/api/config").json()
        assert cfg["credit_value"] == 400 and cfg["price_guides"] == {}
        url = "/api/admin/price-guides"
        assert manager.put(url, json={"discipline": "pilates", "min": 2500, "max": 4800}).status_code == 403
        assert admin.put(url, json={"discipline": "<b>", "min": 2500, "max": 4800}).status_code == 422
        assert admin.put(url, json={"discipline": "pilates", "min": 4800, "max": 2500}).status_code == 422
        assert admin.put(url, json={"discipline": "pilates", "min": 50, "max": 2500}).status_code == 422
        assert admin.put(url, json={"discipline": "pilates", "min": 2500, "max": 4800}).status_code == 200
        # le nom affiché, dans une autre langue et une autre casse, désigne la même discipline
        assert admin.put(url, json={"discipline": "reformer PILATES", "min": 2600, "max": 4800}).status_code == 200
        assert manager.get("/api/config").json()["price_guides"] == {"pilates": {"min": 2600, "max": 4800}}
        # --- la fourchette conseille, elle ne bloque pas : un prix en dehors reste accepté
        day = (core.now_local() + timedelta(days=2)).strftime("%Y-%m-%d")
        cls = {"title": "Hors fourchette", "discipline": "pilates", "time": "08:00", "duration": 50, "capacity": 4, "spots": 2,
               "reference_price": 1000, "date": day}
        assert manager.post("/api/studio/sessions", json=cls).status_code == 200
        assert admin.put(url, json={"discipline": "pilates", "min": 0, "max": 0}).status_code == 200
        assert manager.get("/api/config").json()["price_guides"] == {}


def test_free_disciplines():
    """Chaque studio écrit sa discipline : texte libre, rapproché des noms connus et des disciplines déjà écrites."""
    with client() as admin, client() as manager:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        day = (core.now_local() + timedelta(days=3)).strftime("%Y-%m-%d")
        base = {"title": "Cours libre", "time": "07:00", "duration": 50, "capacity": 6, "spots": 2, "reference_price": 1600, "date": day}

        def add(discipline, **more):
            return manager.post("/api/studio/sessions", json=dict(base, discipline=discipline, **more))

        for wrong in ("x", "12 34", "<script>", "a" * 41):
            assert add(wrong).status_code == 422, wrong
        assert add("  Yoga   aérien ").status_code == 200
        assert add("YOGA AÉRIEN", time="08:00").status_code == 200          # même discipline, autre casse
        assert add("mat pilates", time="09:00").status_code == 200          # nom connu, en anglais
        assert add("يوغا", time="10:00").status_code == 200                 # nom connu, en arabe
        assert add("Pilates Lagree sur Megaformer, niveau avancé", time="11:00").status_code == 422  # 44 caractères
        assert add("Aquabike & renforcement en bassin", time="11:00").status_code == 200  # plus long que l'ancienne limite de 20
        found = {s["title"] + s["start"][11:16]: s["discipline"] for s in manager.get("/api/sessions").json() if s["title"] == "Cours libre"}
        assert found == {"Cours libre07:00": "Yoga aérien", "Cours libre08:00": "Yoga aérien", "Cours libre09:00": "pilates_sol",
                         "Cours libre10:00": "yoga", "Cours libre11:00": "Aquabike & renforcement en bassin"}
        listed = manager.get("/api/config").json()["disciplines"]
        assert listed[:len(core.DISCIPLINES)] == core.DISCIPLINES
        assert listed[len(core.DISCIPLINES):] == ["Aquabike & renforcement en bassin", "Yoga aérien"]
        # --- un cours récurrent et une fourchette de prix portent aussi une discipline libre
        weekly = dict(base, discipline="yoga aérien", days=[1, 3])
        weekly.pop("date")
        assert manager.post("/api/studio/series", json=weekly).status_code == 200
        with core.SessionLocal() as db:
            assert db.scalar(select(core.Series.discipline).where(core.Series.title == "Cours libre")) == "Yoga aérien"
        assert admin.put("/api/admin/price-guides", json={"discipline": "yoga aérien", "min": 1200, "max": 2400}).status_code == 200
        assert manager.get("/api/config").json()["price_guides"] == {"Yoga aérien": {"min": 1200, "max": 2400}}
        assert admin.put("/api/admin/price-guides", json={"discipline": "Yoga aérien", "min": 0, "max": 0}).status_code == 200


def test_admin_renames_and_merges_disciplines():
    with client() as admin, client() as manager:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        day = (core.now_local() + timedelta(days=4)).strftime("%Y-%m-%d")
        base = {"title": "À ranger", "duration": 50, "capacity": 6, "spots": 2, "reference_price": 1600, "date": day}
        for hour, name in (("07:00", "Yoga aerien"), ("08:00", "Aerial yoga"), ("09:00", "Pilate mur")):
            assert manager.post("/api/studio/sessions", json=dict(base, time=hour, discipline=name)).status_code == 200
        url = "/api/admin/disciplines"
        assert manager.get(url).status_code == 403 and manager.put(url, json={"old": "Pilate mur", "new": "Pilates mur"}).status_code == 403
        rows = {r["name"]: r for r in admin.get(url).json()}
        assert rows["Pilate mur"]["sessions"] == 1 and rows["Pilate mur"]["studios"] and "yoga" not in rows
        assert admin.put("/api/admin/price-guides", json={"discipline": "Aerial yoga", "min": 1000, "max": 2000}).status_code == 200
        # --- refus : nom connu, discipline inconnue, même nom, texte invalide
        assert admin.put(url, json={"old": "yoga", "new": "Yoga doux"}).json()["detail"] == "discFixed"
        assert admin.put(url, json={"old": "Inconnue", "new": "Autre"}).status_code == 400
        assert admin.put(url, json={"old": "Pilate mur", "new": "Pilate mur"}).json()["detail"] == "discSame"
        assert admin.put(url, json={"old": "Pilate mur", "new": "<b>"}).json()["detail"] == "badDisc"
        # --- renommer (faute, puis simple changement de casse)
        assert admin.put(url, json={"old": "Pilate mur", "new": " Pilates  mur "}).json() == {"ok": True, "discipline": "Pilates mur", "merged": False}
        assert admin.put(url, json={"old": "Pilates mur", "new": "Pilates Mur"}).json()["discipline"] == "Pilates Mur"
        # --- fusionner deux disciplines libres : la fourchette suit puisque l'arrivée n'en a pas
        assert admin.put(url, json={"old": "Aerial yoga", "new": "yoga AERIEN"}).json() == {"ok": True, "discipline": "Yoga aerien", "merged": True}
        assert manager.get("/api/config").json()["price_guides"] == {"Yoga aerien": {"min": 1000, "max": 2000}}
        found = {s["start"][11:16]: s["discipline"] for s in manager.get("/api/sessions").json() if s["title"] == "À ranger"}
        assert found == {"07:00": "Yoga aerien", "08:00": "Yoga aerien", "09:00": "Pilates Mur"}
        # --- fusionner dans un nom connu : la fourchette de l'arrivée est gardée
        assert admin.put("/api/admin/price-guides", json={"discipline": "yoga", "min": 900, "max": 1800}).status_code == 200
        assert admin.put(url, json={"old": "Yoga aerien", "new": "Yoga"}).json() == {"ok": True, "discipline": "yoga", "merged": True}
        assert manager.get("/api/config").json()["price_guides"] == {"yoga": {"min": 900, "max": 1800}}
        assert "Yoga aerien" not in manager.get("/api/config").json()["disciplines"]
        assert [r["name"] for r in admin.get(url).json() if r["name"] in ("Yoga aerien", "Aerial yoga", "Pilates Mur")] == ["Pilates Mur"]
        assert admin.put("/api/admin/price-guides", json={"discipline": "yoga", "min": 0, "max": 0}).status_code == 200
        actions = [l["action"] for l in admin.get("/api/admin/logs").json()]
        assert "discipline.rename" in actions and "discipline.merge" in actions


def test_admin_kpis():
    """Indicateurs : une séance passée avec une présence et une absence, une vente, comparées à la période d'avant."""
    with client() as admin, client() as manager:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        assert manager.get("/api/admin/kpis").status_code == 403
        assert admin.get("/api/admin/kpis?days=12").status_code == 422
        before = admin.get("/api/admin/kpis?days=7").json()
        now = core.now_local()
        with core.SessionLocal() as db:
            studio = core.Studio(name="Studio KPI", city="Alger", payout_rate=0.5)
            plan = db.scalar(select(core.Plan).limit(1))
            db.add(studio); db.flush()
            past = core.ClassSession(studio_id=studio.id, discipline="Discipline KPI", title="Passée", starts_at=now - timedelta(days=1),
                                     duration=60, capacity=10, gopass_spots=4, reference_price=2000, credits=5)
            old = core.ClassSession(studio_id=studio.id, discipline="Discipline KPI", title="Ancienne", starts_at=now - timedelta(days=10),
                                    duration=60, capacity=10, gopass_spots=2, reference_price=2000, credits=5)
            db.add_all([past, old]); db.flush()
            users = [core.User(name=f"k{i}", email=f"kpi{i}@test.dz", password_hash="x", credits=3) for i in range(4)]
            users[3].created_at = now - timedelta(days=10)
            db.add_all(users); db.flush()
            db.add_all([
                core.Booking(user_id=users[0].id, session_id=past.id, credits=5, code="GP-KPI001", status="attended"),
                core.Booking(user_id=users[1].id, session_id=past.id, credits=5, code="GP-KPI002", status="booked"),
                core.Booking(user_id=users[2].id, session_id=past.id, credits=5, code="GP-KPI003", status="cancelled", refunded=True),
                core.Booking(user_id=users[3].id, session_id=old.id, credits=5, code="GP-KPI004", status="attended",
                             created_at=now - timedelta(days=11)),
                core.Payment(user_id=users[0].id, plan_id=plan.id, amount=4000, credits=10, method="cash", status="paid", paid_at=now),
                core.Payment(user_id=users[3].id, plan_id=plan.id, amount=9500, credits=25, method="cash", status="paid",
                             paid_at=now - timedelta(days=9)),
                core.Payment(user_id=users[1].id, plan_id=plan.id, amount=16000, credits=45, method="online", status="pending"),
            ])
            db.commit()
        k = admin.get("/api/admin/kpis?days=7").json()
        p, q, b, bq = k["period"], k["previous"], before["period"], before["previous"]
        assert p["revenue"] - b["revenue"] == 4000 and p["payments"] - b["payments"] == 1
        assert q["revenue"] - bq["revenue"] == 9500
        assert p["due"] - b["due"] == 2000 and p["margin"] == p["revenue"] - p["due"]   # présence + absence, à 50 %
        assert q["due"] - bq["due"] == 1000
        assert p["new_members"] - b["new_members"] == 3 and q["new_members"] - bq["new_members"] == 1
        assert p["bookings"] - b["bookings"] == 3 and p["cancelled"] - b["cancelled"] == 1
        assert p["attended"] - b["attended"] == 1 and p["no_show"] - b["no_show"] == 1 and p["sessions"] - b["sessions"] == 1
        assert k["days"] == 7 and len(k["series"]) == 7 and sum(x["bookings"] for x in k["series"]) == p["bookings"]
        assert k["series"][-1]["bookings"] - before["series"][-1]["bookings"] == 3
        assert {"name": "Discipline KPI", "bookings": 3} in k["top_disciplines"]
        assert {"name": "Studio KPI", "bookings": 3} in k["top_studios"]
        assert k["now"]["credits"] - before["now"]["credits"] == 12
        assert k["now"]["credits_value"] == k["now"]["credits"] * 400 and k["now"]["credits_payout"] == k["now"]["credits"] * 300 and k["now"]["studios"] - before["now"]["studios"] == 1
        wide = admin.get("/api/admin/kpis?days=90").json()
        assert wide["step"] == 7 and len(wide["series"]) == 13 and sum(x["bookings"] for x in wide["series"]) == wide["period"]["bookings"]
        assert wide["period"]["revenue"] - p["revenue"] >= 9500


def test_kpi_rates_alone():
    """Taux isolés sur une base où seules ces séances existent dans la fenêtre : remplissage et présence."""
    from app import kpis
    assert kpis._rate(1, 2) == 50 and kpis._rate(3, 4) == 75 and kpis._rate(0, 0) is None


def test_full_partner_application():
    """La demande de partenariat porte le contact, l'adresse et la position ; la validation les reporte sur le studio."""
    with client() as visitor, client() as admin:
        login(admin, "admin@test.dz")
        full = {"kind": "gym", "name": "Salle Atlas", "disciplines": "musculation, cross-training", "city": "Oran", "area": "Akid Lotfi",
                "address": "4 boulevard Millénium", "lat": 35.7102, "lng": -0.5921, "contact_name": "Karim M.", "phone": "+213 (0)550-12.34.56",
                "email": "Atlas@Salle.dz", "link": "instagram.com/salleatlas", "message": "Ouvert 7 j/7."}
        for missing in ("contact_name", "phone", "address"):
            assert visitor.post("/api/applications", json={k: v for k, v in full.items() if k != missing}).status_code == 422, missing
        for wrong in ({"phone": "appelez-moi"}, {"phone": "12345"}, {"kind": "bar"}, {"lat": 48.85, "lng": 2.35}, {"lng": None}, {"address": "x"}):
            assert visitor.post("/api/applications", json=dict(full, **wrong)).status_code == 422, wrong
        assert visitor.post("/api/applications", json=full).status_code == 200
        row = admin.get("/api/admin/overview").json()["applications"][0]
        assert row["name"] == "Salle Atlas" and row["kind"] == "gym" and row["phone"] == "+2130550123456"
        assert row["contact_name"] == "Karim M." and row["address"] == "4 boulevard Millénium" and row["lat"] == 35.7102
        assert row["link"] == "instagram.com/salleatlas" and row["message"] == "Ouvert 7 j/7."
        # --- sans position : accepté, la carte est facultative
        light = dict(full, name="Studio Sans Carte", email="sanscarte@test.dz")
        del light["lat"], light["lng"]
        assert visitor.post("/api/applications", json=light).status_code == 200
        assert admin.get("/api/admin/overview").json()["applications"][0]["lat"] is None
        # --- validation : le studio reçoit le quartier, l'adresse, la position et le contact
        r = admin.post(f"/api/admin/applications/{row['id']}/approve", json={"manager_name": "", "area": ""})
        assert r.status_code == 200
        studio = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["name"] == "Salle Atlas"][0]
        assert studio["phone"] == "+2130550123456" and studio["contact_name"] == "Karim M."
        public = [s for s in visitor.get("/api/studios").json() if s["name"] == "Salle Atlas"][0]
        assert public["area"] == "Akid Lotfi" and public["address"] == "4 boulevard Millénium" and public["lat"] == 35.7102
        assert "phone" not in public and "contact_name" not in public      # le téléphone reste réservé à l'administration
        with core.SessionLocal() as db:
            assert db.scalar(select(core.User.name).where(core.User.email == "atlas@salle.dz")) == "Karim M."


def test_whatsapp_notifications(monkeypatch):
    """WhatsApp : numéro et accord du membre, modèle envoyé à la réservation, rien sans accord ni sans réglage."""
    from app import push, whatsapp
    for raw, clean in (("0550 12 34 56", "+213550123456"), ("+213 (0)550-12.34.56", "+213550123456"), ("00213770112233", "+213770112233"),
                       ("213661223344", "+213661223344"), ("+33 6 12 34 56 78", "+33612345678"), ("0212345678", None), ("abc", None), ("055", None)):
        assert whatsapp.clean_number(raw) == clean, raw
    sent = []

    class Reply:
        status_code, text = 200, "{}"

    def fake_post(url, **kw):
        sent.append((url, kw["json"], kw["headers"]))
        return Reply()

    monkeypatch.setattr(whatsapp.httpx, "post", fake_post)
    with client() as admin, client() as member:
        login(admin, "admin@test.dz")
        r = member.post("/api/auth/register", json={"name": "Wafa", "email": "wafa@test.dz", "password": "motdepasse1", "lang": "ar"})
        assert r.status_code == 200 and r.json()["whatsapp"] == {"phone": "", "ok": False}
        uid = r.json()["id"]
        assert member.get("/api/config").json()["whatsapp"] is False
        assert member.put("/api/me/whatsapp", json={"phone": "12", "ok": True}).status_code == 422
        assert admin.put("/api/me/whatsapp", json={"phone": "0550123456", "ok": True}).status_code == 403
        assert member.put("/api/me/whatsapp", json={"phone": "0550 12 34 56", "ok": True}).json()["whatsapp"] == {"phone": "+213550123456", "ok": True}
        # --- non réglé : rien ne part, même avec l'accord
        assert push.notify(uid, "reminder", title="Yoga", time="18:00", studio="Zen") == 0 and sent == []
        monkeypatch.setattr(core.settings, "whatsapp_token", "jeton-de-test")
        monkeypatch.setattr(core.settings, "whatsapp_phone_id", "1234567890")
        assert member.get("/api/config").json()["whatsapp"] is True
        assert push.notify(uid, "reminder", title="Yoga", time="18:00", studio="Zen") == 1
        url, body, headers = sent[-1]
        assert url == "https://graph.facebook.com/v23.0/1234567890/messages" and headers["Authorization"] == "Bearer jeton-de-test"
        assert body["to"] == "213550123456" and body["type"] == "template"
        assert body["template"]["name"] == "gopass_rappel" and body["template"]["language"] == {"code": "ar"}
        assert [p["text"] for p in body["template"]["components"][0]["parameters"]] == ["Yoga", "18:00", "Zen"]
        # --- une réservation envoie la confirmation
        plan = admin.get("/api/admin/overview").json()["plans"][0]["id"]
        assert admin.post("/api/admin/payments/cash", json={"email": "wafa@test.dz", "plan_id": plan}).status_code == 200
        target = [s for s in member.get("/api/sessions").json() if s["left"] > 0 and s["credits"] <= 5][0]
        before = len(sent)
        assert member.post("/api/bookings", json={"session_id": target["id"]}).status_code == 200
        assert len(sent) == before + 1 and sent[-1][1]["template"]["name"] == "gopass_reservation"
        assert sent[-1][1]["template"]["components"][0]["parameters"][0]["text"] == target["title"]
        # --- un refus de Meta ne fait rien échouer
        Reply.status_code = 400
        assert push.notify(uid, "wait_ok", title="Yoga", when="03/12 18:00") == 0
        Reply.status_code = 200
        # --- retirer son accord efface le numéro et arrête les envois
        assert member.put("/api/me/whatsapp", json={"phone": "", "ok": False}).json()["whatsapp"] == {"phone": "", "ok": False}
        with core.SessionLocal() as db:
            assert db.get(core.MemberPhone, uid) is None
        before = len(sent)
        assert push.notify(uid, "reminder", title="Yoga", time="18:00", studio="Zen") == 0 and len(sent) == before


def test_admin_resets_manager_password():
    with client() as admin, client() as manager, client() as other:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        studio = [s for s in admin.get("/api/admin/overview").json()["studios"] if "file@test.dz" in s["managers"]][0]
        url = f"/api/admin/studios/{studio['id']}/manager-password"
        assert manager.put(url, json={"password": "nouveau-secret-1"}).status_code == 403
        assert admin.put(url, json={"password": "court"}).status_code == 422
        assert admin.put("/api/admin/studios/999999/manager-password", json={"password": "nouveau-secret-1"}).status_code == 404
        r = admin.put(url, json={"password": "nouveau-secret-1"})
        assert r.status_code == 200 and r.json()["managers"] == ["file@test.dz"]
        assert other.post("/api/auth/login", json={"email": "file@test.dz", "password": "motdepasse1"}).status_code == 401
        assert other.post("/api/auth/login", json={"email": "file@test.dz", "password": "nouveau-secret-1"}).status_code == 200
        last = admin.get("/api/admin/logs").json()[0]
        assert last["action"] == "studio.password" and "nouveau-secret-1" not in last["detail"]
        assert admin.put(url, json={"password": "motdepasse1"}).status_code == 200      # remis pour les autres tests


def test_live_states():
    """Une réservation devient acquise 12 h avant la séance, présente ou non ; seule l'annulation gratuite la retire."""
    from app import live
    now = datetime(2026, 12, 4, 15, 0)
    h = lambda x: now + timedelta(hours=x)
    assert live.state("booked", False, h(20), 60, now) == "free"
    assert live.state("booked", False, h(11.9), 60, now) == "locked"
    assert live.state("booked", False, h(-0.5), 60, now) == "live"
    assert live.state("booked", False, h(-2), 60, now) == "no_show"
    assert live.state("attended", False, h(-2), 60, now) == "attended"
    assert live.state("cancelled", False, h(3), 60, now) == "late"
    assert live.state("cancelled", True, h(30), 60, now) is None
    assert live.state("studio_cancelled", True, h(3), 60, now) is None


def test_admin_live(monkeypatch):
    """Onglet « En direct » : argent acquis par séance, réservations encore annulables, annulations datées, fil d'activité."""
    from app import live
    fixed = core.now_local().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(live, "now_local", lambda: fixed)
    monkeypatch.setattr(logic, "now_local", lambda: fixed)
    monkeypatch.setattr(live, "FEED_SIZE", 1000)      # la base de test contient les événements des autres tests
    with client() as admin, client() as manager:
        login(admin, "admin@test.dz")
        login(manager, "file@test.dz")
        assert manager.get("/api/admin/live").status_code == 403
        before = admin.get("/api/admin/live").json()
        with core.SessionLocal() as db:
            studio = core.Studio(name="Studio Direct", city="Alger", payout_rate=0.75)
            db.add(studio); db.flush()
            def sess(title, hours, duration=60):
                s = core.ClassSession(studio_id=studio.id, discipline="Yoga", title=title, starts_at=fixed + timedelta(hours=hours),
                                      duration=duration, capacity=10, gopass_spots=4, reference_price=2000, credits=5)
                db.add(s); db.flush(); return s
            locked, free, done, running = sess("D verrouillée", 3), sess("D libre", 20), sess("D passée", -2), sess("D en cours", -1 / 6)
            twins = [core.Studio(name="Oran A", city="Oran Test"), core.Studio(name="Oran B", city="ORAN  test"),
                     core.Studio(name="Studio Sans Séance", city="Alger"), core.Studio(name="Studio Fermé", city="Alger", is_active=False)]
            db.add_all(twins); db.flush()
            for t in twins[:2]:
                db.add(core.ClassSession(studio_id=t.id, discipline="Yoga", title="D Oran", starts_at=fixed + timedelta(hours=1),
                                         duration=60, capacity=10, gopass_spots=3, reference_price=1000, credits=3))
            users = [core.User(name=f"d{i}", email=f"direct{i}@test.dz", password_hash="x", credits=20) for i in range(7)]
            db.add_all(users); db.flush()
            plan = [(locked, "booked"), (locked, "booked"), (free, "booked"), (done, "attended"), (done, "booked"),
                    (running, "booked"), (free, "booked")]
            books = [core.Booking(user_id=users[i].id, session_id=s.id, credits=5, code=f"GP-LIV{i:03d}", status=st)
                     for i, (s, st) in enumerate(plan)]
            db.add_all(books); db.commit()
            uid = [u.id for u in users]; bid = [b.id for b in books]
        with core.SessionLocal() as db:
            assert logic.cancel_booking(db, uid[1], bid[1])[0].refunded is False      # 3 h avant : dû au studio
        with core.SessionLocal() as db:
            assert logic.cancel_booking(db, uid[2], bid[2])[0].refunded is True       # 20 h avant : crédits rendus
            price = live.credit_price(db)
        r = admin.get("/api/admin/live").json()
        board = {s["title"]: s for s in r["sessions"]}
        assert board["D verrouillée"]["phase"] == "locked" and board["D verrouillée"]["taken"] == 1 and board["D verrouillée"]["late"] == 1
        assert board["D verrouillée"]["payout"] == 3000 and board["D verrouillée"]["revenue"] == round(10 * price)
        assert board["D libre"]["phase"] == "free" and board["D libre"]["taken"] == 1 and board["D libre"]["payout"] == 0
        assert board["D libre"]["pending"] == round(5 * price)
        assert board["D passée"]["phase"] == "done" and board["D passée"]["attended"] == 1 and board["D passée"]["no_show"] == 1
        assert board["D passée"]["payout"] == 3000 and board["D en cours"]["phase"] == "live" and board["D en cours"]["payout"] == 1500
        t, tb = r["today"], before["today"]
        assert t["earned"]["n"] - tb["earned"]["n"] == 5 and t["earned"]["payout"] - tb["earned"]["payout"] == 7500
        assert t["buckets"]["late"]["n"] - tb["buckets"]["late"]["n"] == 1 and t["buckets"]["no_show"]["n"] - tb["buckets"]["no_show"]["n"] == 1
        assert r["week"]["pending"]["n"] - before["week"]["pending"]["n"] >= 1
        assert r["week"]["cancel_free"] - before["week"]["cancel_free"] == 1
        assert t["earned"]["margin"] == t["earned"]["revenue"] - t["earned"]["payout"]
        kinds = {(x["kind"], x.get("who") or x.get("title")) for x in r["feed"]}
        assert ("cancel_late", "d1") in kinds and ("cancel_free", "d2") in kinds
        assert ("lock", "D verrouillée") in kinds and ("lock", "D passée") in kinds and ("lock", "D libre") not in kinds
        lock = [x for x in r["feed"] if x["kind"] == "lock" and x["title"] == "D verrouillée"][0]
        assert lock["n"] == 2 and lock["payout"] == 3000
        assert r["feed"] == sorted(r["feed"], key=lambda x: x["at"], reverse=True)
        # --- par studio et par ville : mêmes montants que les totaux, villes regroupées sans tenir compte de la casse
        row = [x for x in r["geo"]["today"]["studios"] if x["name"] == "Studio Direct"][0]
        assert row["sessions"] == 3 and row["spots"] == 12 and row["taken"] == 4 and row["fill"] == 33
        assert row["payout"] == 7500 and row["attended"] == 1 and row["no_show"] == 1 and row["late"] == 1 and row["attendance"] == 50
        assert row["city"] == "Alger" and row["key"] == "alger" and "Studio Direct" not in r["idle_studios"]
        assert "Studio Sans Séance" in r["idle_studios"] and "Studio Fermé" not in r["idle_studios"]
        city = lambda data, key: ([x for x in data["geo"]["today"]["cities"] if x["key"] == key] or [{"payout": 0, "studios": 0, "sessions": 0}])[0]
        assert city(r, "alger")["payout"] - city(before, "alger")["payout"] == 7500
        assert city(r, "alger")["studios"] - city(before, "alger")["studios"] == 1
        assert city(r, "oran test")["studios"] == 2 and city(r, "oran test")["sessions"] == 2 and city(r, "oran test")["name"] in ("Oran Test", "ORAN  test")
        for scope in ("today", "month"):
            g = r["geo"][scope]
            assert sum(x["payout"] for x in g["studios"]) == sum(x["payout"] for x in g["cities"]) == r[scope]["earned"]["payout"]
            assert sum(x["taken"] for x in g["cities"]) == r[scope]["taken"] and sum(x["spots"] for x in g["cities"]) == r[scope]["spots"]
        with core.SessionLocal() as db:
            assert {c.kind for c in db.scalars(select(core.Cancellation).where(core.Cancellation.booking_id.in_(bid[1:3])))} == {"late", "free"}


def test_coach_is_optional():
    """Nom du coach : facultatif à la création, modifiable pour tout le cours ou pour une seule séance."""
    with client() as admin, client() as studio, client() as visitor:
        login(admin, "admin@test.dz")
        admin.post("/api/admin/studios", json={"name": "Studio Coach", "city": "Alger", "area": "Hydra",
                   "manager_name": "Gérante", "manager_email": "coach@test.dz", "manager_password": "motdepasse1"})
        login(studio, "coach@test.dz")
        body = {"title": "Barre au sol", "discipline": "pilates", "time": "23:50", "duration": 45, "capacity": 8,
                "spots": 3, "reference_price": 1600, "days": [0, 1, 2, 3, 4, 5, 6]}
        assert studio.post("/api/studio/series", json=body).status_code == 200                       # sans coach
        assert studio.post("/api/studio/series", json=dict(body, title="Yoga coach", coach="  Sarah   B. ")).status_code == 200
        assert studio.post("/api/studio/series", json=dict(body, coach="x" * 61)).status_code == 422
        dash = studio.get("/api/studio/dashboard").json()
        plain = [s for s in dash["series"] if s["title"] == "Barre au sol"][0]
        named = [s for s in dash["series"] if s["title"] == "Yoga coach"][0]
        assert plain["coach"] == "" and named["coach"] == "Sarah B."
        mine = lambda: [s for s in visitor.get("/api/sessions").json() if s["studio"] == "Studio Coach"]
        assert {s["coach"] for s in mine() if s["title"] == "Yoga coach"} == {"Sarah B."}
        assert {s["coach"] for s in mine() if s["title"] == "Barre au sol"} == {""}
        # --- coach ajouté après coup à tout le cours, puis remplacé pour une seule séance
        assert studio.put(f"/api/studio/series/{plain['id']}/coach", json={"coach": "Karim"}).json()["coach"] == "Karim"
        barre = [s for s in mine() if s["title"] == "Barre au sol"]
        assert {s["coach"] for s in barre} == {"Karim"}
        one = barre[-1]
        assert studio.patch(f"/api/studio/sessions/{one['id']}", json={"spots": 3, "coach": "Lila"}).status_code == 200
        assert studio.patch(f"/api/studio/sessions/{barre[0]['id']}", json={"spots": 3}).status_code == 200   # coach absent : inchangé
        after = {s["id"]: s["coach"] for s in mine() if s["title"] == "Barre au sol"}
        assert after[one["id"]] == "Lila" and after[barre[0]["id"]] == "Karim"
        assert studio.put(f"/api/studio/series/{named['id']}/coach", json={"coach": ""}).json()["coach"] == ""
        assert {s["coach"] for s in mine() if s["title"] == "Yoga coach"} == {""}
        # --- un autre studio ne peut pas y toucher ; séance à la date avec coach
        with client() as other:
            login(other, "studio@test.dz")
            assert other.put(f"/api/studio/series/{plain['id']}/coach", json={"coach": "Intrus"}).status_code == 404
        day = (core.now_local() + timedelta(days=3)).strftime("%Y-%m-%d")
        assert studio.post("/api/studio/sessions", json=dict(body, days=[], date=day, title="Atelier", coach="Nora")).status_code == 200
        assert [s["coach"] for s in mine() if s["title"] == "Atelier"] == ["Nora"]


def test_settlements_every_30_days(monkeypatch):
    """Virements par périodes de 30 jours depuis la date de début du studio : échéance, RIB, validation, e-mail."""
    from app import payouts
    now = core.now_local()
    with client() as admin, client() as manager, client() as member:
        login(admin, "admin@test.dz")
        admin.post("/api/admin/studios", json={"name": "Studio Virement", "city": "Alger", "area": "Hydra",
                   "manager_name": "Gérante", "manager_email": "virement@test.dz", "manager_password": "motdepasse1"})
        login(manager, "virement@test.dz")
        member.post("/api/auth/register", json={"name": "Lina", "email": "virmembre@test.dz", "password": "motdepasse1"})
        with core.SessionLocal() as db:
            studio = db.scalar(select(core.Studio).where(core.Studio.name == "Studio Virement"))
            studio.created_at = now.replace(hour=12) - timedelta(days=70)   # périodes 1 et 2 terminées, période 3 en cours
            studio.payout_rate = 0.5
            sid = studio.id
            start = payouts.start_of(studio)
            users = [core.User(name=f"v{i}", email=f"vir{i}@test.dz", password_hash="x") for i in range(5)]
            db.add_all(users); db.flush()
            def sess(day, title):
                s = core.ClassSession(studio_id=sid, discipline="Yoga", title=title, starts_at=start + timedelta(days=day, hours=10),
                                      duration=60, capacity=10, gopass_spots=5, reference_price=2000, credits=5)
                db.add(s); db.flush(); return s
            p1, p2, p3 = sess(5, "V période 1"), sess(45, "V période 2"), sess(62, "V période 3")
            for i, (s, st, ref) in enumerate([(p1, "attended", False), (p1, "booked", False), (p1, "cancelled", True),
                                               (p2, "cancelled", False), (p3, "attended", False)]):
                db.add(core.Booking(user_id=users[i].id, session_id=s.id, credits=5, code=f"GP-VIR{i:03d}", status=st, refunded=ref))
            db.commit()
            day = lambda n: (start + timedelta(days=n)).strftime("%Y-%m-%d")
        assert manager.get("/api/admin/settlements").status_code == 403
        mine = lambda: [s for s in admin.get("/api/admin/settlements").json()["studios"] if s["studio_id"] == sid][0]
        row = mine()
        assert row["start"] == day(0) and row["bank"] is None
        assert [(d["period"], d["from"], d["to"], d["due_date"], d["count"], d["amount"]) for d in row["due"]] == [
            (1, day(0), day(29), day(30), 2, 2000), (2, day(30), day(59), day(60), 1, 1000)]
        assert row["due"][0]["late_days"] == 40 and row["due"][1]["late_days"] == 10
        assert row["current"]["period"] == 3 and row["current"]["amount"] == 1000 and row["current"]["due_date"] == day(90) and row["current"]["days_left"] == 20
        data = admin.get("/api/admin/settlements").json()
        assert "Studio Virement" in data["summary"]["missing_bank"] and data["summary"]["due_count"] >= 2
        assert any(d["studio_id"] == sid and d["bank"] is None for d in data["due"])
        # --- coordonnées bancaires : saisies par le studio, corrigées par l'administration, jamais publiques
        assert manager.get("/api/studio/bank").json() == {"bank": None}
        bank = {"holder": "SARL Studio Virement", "bank": "BNA Hydra", "rib": "001 00612 0300000123 45"}
        assert manager.put("/api/studio/bank", json=dict(bank, rib="1234")).status_code == 422
        assert manager.put("/api/studio/bank", json=dict(bank, rib="0010061203000001234X")).status_code == 422
        assert manager.put("/api/studio/bank", json=bank).json()["bank"]["rib"] == "00100612030000012345"
        assert mine()["bank"]["holder"] == "SARL Studio Virement"
        assert admin.put(f"/api/admin/studios/{sid}/bank", json=dict(bank, bank="CPA Alger")).json()["bank"] == "CPA Alger"
        assert member.get("/api/studio/bank").status_code == 403 and member.put(f"/api/admin/studios/{sid}/bank", json=bank).status_code == 403
        assert "00100612030000012345" not in member.get(f"/api/studios/{sid}").text
        assert "00100612030000012345" not in admin.get("/api/admin/logs").text
        # --- e-mail à l'administration : une fois par virement à faire
        sent = []
        monkeypatch.setattr(core.settings.__class__, "mail_enabled", property(lambda self: True))
        monkeypatch.setattr(logic, "send_mail", lambda to, kind, lang, **v: sent.append((to, kind, v)) or True)
        assert payouts.notify_due() >= 2 and payouts.notify_due() == 0 and len(sent) == 1
        assert sent[0][0] == "admin@test.dz" and "Studio Virement : 2000 DA" in sent[0][2]["lines"] and "00100612" not in sent[0][2]["lines"]
        # --- pas de virement sans registre de commerce vérifié
        assert admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 1}).json()["detail"] == "eDocMissing"
        pdf = b"%PDF-1.4 registre de test"
        assert manager.put("/api/studio/documents/rc", content=pdf, headers={"Content-Type": "application/pdf"}).status_code == 200
        assert admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 1}).json()["detail"] == "eDocMissing"   # reçu, pas vérifié
        assert admin.post(f"/api/admin/studios/{sid}/documents/rc/review", json={"status": "verified"}).status_code == 200
        # --- validation du virement : période terminée seulement, une seule fois, montant figé
        assert manager.post("/api/admin/settlements", json={"studio_id": sid, "period": 1}).status_code == 403
        assert admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 3}).json()["detail"] == "ePeriodOpen"
        r = admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 1, "reference": " VIR-2026-001 "})
        assert r.status_code == 200 and r.json()["amount"] == 2000
        assert admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 1}).status_code == 409
        row, data = mine(), admin.get("/api/admin/settlements").json()
        assert [d["period"] for d in row["due"]] == [2]
        done = [p for p in data["paid"] if p["studio_id"] == sid]
        assert done[0]["amount"] == 2000 and done[0]["reference"] == "VIR-2026-001" and done[0]["from"] == day(0) and done[0]["to"] == day(29)
        # --- côté studio : période en cours et historique
        st = manager.get("/api/studio/statement").json()
        assert st["period"] == 3 and st["total"] == 1000 and len(st["lines"]) == 1 and st["due_date"] == day(90)
        assert [(h["period"], h["amount"], bool(h["paid_at"])) for h in st["history"]] == [(2, 1000, False), (1, 2000, True)]
        # --- annulation de la validation, puis période sans rien de dû
        assert admin.post("/api/admin/settlements/undo", json={"studio_id": sid, "period": 1}).status_code == 200
        assert [d["period"] for d in mine()["due"]] == [1, 2]
        assert admin.post("/api/admin/settlements", json={"studio_id": sid, "period": 2}).status_code == 200
        assert [d["period"] for d in mine()["due"]] == [1]                      # la période 1 reste due même si la 2 est réglée
        with core.SessionLocal() as db:
            empty = core.Studio(name="Studio Sans Dû", city="Alger", created_at=now - timedelta(days=40))
            db.add(empty); db.commit(); eid = empty.id
        assert admin.post("/api/admin/settlements", json={"studio_id": eid, "period": 1}).json()["detail"] == "eNothingDue"
        assert [s for s in admin.get("/api/admin/settlements").json()["studios"] if s["studio_id"] == eid][0]["due"] == []


def test_studio_phone():
    """Téléphone du studio : saisi à la création, corrigé par l'administration ou par le studio, jamais public."""
    with client() as admin, client() as manager, client() as visitor:
        login(admin, "admin@test.dz")
        body = {"name": "Studio Tel", "city": "Alger", "area": "Hydra", "manager_name": "Gérante",
                "manager_email": "tel@test.dz", "manager_password": "motdepasse1"}
        assert admin.post("/api/admin/studios", json=dict(body, phone="abc")).status_code == 422
        assert admin.post("/api/admin/studios", json=dict(body, phone="0550 12 34 56")).status_code == 200
        row = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["name"] == "Studio Tel"][0]
        assert row["phone"].replace(" ", "") == "0550123456" and row["contact_name"] == "Gérante"
        edit = {"name": "Studio Tel", "city": "Alger", "area": "Hydra", "description": "", "payout_rate": 0.75}
        assert admin.put(f"/api/admin/studios/{row['id']}", json=edit).status_code == 200                    # sans téléphone : inchangé
        assert admin.put(f"/api/admin/studios/{row['id']}", json=dict(edit, phone="12")).status_code == 422
        assert admin.put(f"/api/admin/studios/{row['id']}", json=dict(edit, phone="+213 661 00 11 22")).status_code == 200
        login(manager, "tel@test.dz")
        assert manager.get("/api/studio/phone").json()["phone"].replace(" ", "") == "+213661001122"
        assert manager.put("/api/studio/phone", json={"phone": "pas un numéro"}).status_code == 422
        assert manager.put("/api/studio/phone", json={"phone": "0770 99 88 77"}).status_code == 200
        pay = [s for s in admin.get("/api/admin/settlements").json()["studios"] if s["studio_id"] == row["id"]][0]
        assert pay["phone"].replace(" ", "") == "0770998877"
        assert "0770" not in visitor.get(f"/api/studios/{row['id']}").text and visitor.get("/api/studio/phone").status_code == 401
        assert "Studio Tel" not in admin.get("/api/admin/settlements").json()["summary"]["missing_phone"]


def test_studio_documents():
    """Justificatifs : dépôt par le studio (image ou PDF), lecture réservée, vérification ou refus par l'administration."""
    with client() as admin, client() as manager, client() as other, client() as visitor:
        login(admin, "admin@test.dz")
        admin.post("/api/admin/studios", json={"name": "Studio Docs", "city": "Alger", "area": "Hydra", "manager_name": "G",
                   "manager_email": "docs@test.dz", "manager_password": "motdepasse1", "phone": "0550000001"})
        login(manager, "docs@test.dz"); login(other, "studio@test.dz")
        sid = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["name"] == "Studio Docs"][0]["id"]
        assert manager.get("/api/studio/documents").json()["documents"] == {"rc": None, "nif": None, "rib": None}
        pdf, jpg = b"%PDF-1.7 contenu", b"\xff\xd8\xff\xe0 image"
        put = lambda c, kind, data, ctype: c.put(f"/api/studio/documents/{kind}", content=data, headers={"Content-Type": ctype})
        assert put(manager, "rc", b"<html>pas un pdf", "application/pdf").status_code == 422
        assert put(manager, "rc", pdf, "text/html").status_code == 422
        assert put(manager, "rc", b"%PDF-" + b"x" * 5_000_001, "application/pdf").status_code == 422
        assert put(manager, "passeport", pdf, "application/pdf").status_code == 404
        assert put(visitor, "rc", pdf, "application/pdf").status_code == 401
        docs = put(manager, "rc", pdf, "application/pdf").json()["documents"]
        assert docs["rc"]["status"] == "received" and docs["rc"]["pdf"] is True and docs["nif"] is None
        assert put(manager, "nif", jpg, "image/jpeg").json()["documents"]["nif"]["pdf"] is False
        # --- lecture : le gérant du studio et l'administration, personne d'autre
        r = manager.get("/api/studio/documents/rc/file")
        assert r.content == pdf and r.headers["content-type"] == "application/pdf" and "no-store" in r.headers["cache-control"]
        assert "sandbox" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
        assert admin.get(f"/api/admin/studios/{sid}/documents/nif/file").content == jpg
        assert other.get(f"/api/admin/studios/{sid}/documents/rc/file").status_code == 403
        assert visitor.get(f"/api/admin/studios/{sid}/documents/rc/file").status_code == 401
        assert other.get("/api/studio/documents/rc/file").status_code == 404        # un autre studio ne voit que les siens
        # --- vérification
        row = lambda: [s for s in admin.get("/api/admin/settlements").json()["studios"] if s["studio_id"] == sid][0]
        assert row()["verified"] is False and row()["docs"]["rc"]["status"] == "received"
        review = lambda kind, body: admin.post(f"/api/admin/studios/{sid}/documents/{kind}/review", json=body)
        assert manager.post(f"/api/admin/studios/{sid}/documents/rc/review", json={"status": "verified"}).status_code == 403
        assert review("rc", {"status": "rejected"}).status_code == 422                     # un refus demande un motif
        assert review("rib", {"status": "verified"}).status_code == 404                   # rien de déposé
        assert review("rc", {"status": "rejected", "note": "Document illisible"}).status_code == 200
        assert manager.get("/api/studio/documents").json()["documents"]["rc"]["note"] == "Document illisible" and row()["verified"] is False
        assert put(manager, "rc", pdf, "application/pdf").json()["documents"]["rc"]["status"] == "received"   # nouveau dépôt : à revérifier
        assert review("rc", {"status": "verified"}).status_code == 200 and row()["verified"] is True
        assert put(manager, "rc", jpg, "image/jpeg").status_code == 200 and row()["verified"] is False      # remplacé : à revérifier


def test_demo_accounts():
    """Comptes de démonstration : deux studios avec leurs cours, un membre avec des crédits ; relancer ne duplique rien."""
    with client() as admin, client() as manager, client() as member:
        login(admin, "admin@test.dz"); login(manager, "studio@test.dz")
        assert manager.post("/api/admin/demo").status_code == 403
        first = admin.post("/api/admin/demo").json()["accounts"]
        assert [a["kind"] for a in first] == ["studio", "studio", "member"]
        assert all(a["password"].startswith("gp-") and len(a["password"]) == 17 for a in first)
        for a in first:
            r = member.post("/api/auth/login", json={"email": a["email"], "password": a["password"]})
            assert r.status_code == 200, a["email"]
            me = member.get("/api/me").json()
            assert me["role"] == a["kind"]
            if a["kind"] == "studio":
                dash = member.get("/api/studio/dashboard").json()
                assert len(dash["series"]) == 3 and len(dash["sessions"]) >= 4
            else:
                assert me["credits"] == 25
            member.post("/api/auth/logout")
        sessions = [s for s in member.get("/api/sessions").json() if s["studio"].startswith("Démo")]
        assert {s["studio"] for s in sessions} == {"Démo · Atelier Reformer", "Démo · Zen Yoga"} and any(s["coach"] for s in sessions)
        n_studios = len(admin.get("/api/admin/overview").json()["studios"])
        second = admin.post("/api/admin/demo").json()["accounts"]
        assert len(admin.get("/api/admin/overview").json()["studios"]) == n_studios
        assert [a["password"] for a in second] != [a["password"] for a in first]
        assert member.post("/api/auth/login", json={"email": first[0]["email"], "password": first[0]["password"]}).status_code != 200
        assert "gp-" not in admin.get("/api/admin/logs").text


def test_studio_closes_account():
    """Le gérant ferme son studio : séances à venir annulées et remboursées, compte effacé, montant dû conservé."""
    from app import payouts
    with client() as admin, client() as manager, client() as member:
        login(admin, "admin@test.dz")
        admin.post("/api/admin/studios", json={"name": "Studio Fermeture", "city": "Alger", "area": "Hydra", "manager_name": "Gérante Fermeture",
                   "manager_email": "ferme@test.dz", "manager_password": "motdepasse1", "phone": "0550000077"})
        login(manager, "ferme@test.dz")
        body = {"title": "Yoga fermeture", "discipline": "yoga", "time": "23:50", "duration": 45, "capacity": 8, "spots": 3,
                "reference_price": 1600, "days": [0, 1, 2, 3, 4, 5, 6]}
        assert manager.post("/api/studio/series", json=body).status_code == 200
        member.post("/api/auth/register", json={"name": "Membre F", "email": "membref@test.dz", "password": "motdepasse1"})
        with core.SessionLocal() as db:
            u = db.scalar(select(core.User).where(core.User.email == "membref@test.dz"))
            logic.move_credits(db, u, 20, "test"); db.commit(); uid = u.id
            sid = db.scalar(select(core.User).where(core.User.email == "ferme@test.dz")).studio_id
            db.get(core.Studio, sid).created_at = core.now_local() - timedelta(days=2)    # la séance passée tombe dans la période en cours, à toute heure
            past = core.ClassSession(studio_id=sid, discipline="yoga", title="Passée", starts_at=core.now_local() - timedelta(hours=3),
                                     duration=45, capacity=8, gopass_spots=3, reference_price=1600, credits=4)
            db.add(past); db.flush()
            db.add(core.Booking(user_id=uid, session_id=past.id, credits=4, code="GP-FERME1", status="attended")); db.commit()
        upcoming = [s for s in member.get("/api/sessions").json() if s["title"] == "Yoga fermeture"]
        assert member.post("/api/bookings", json={"session_id": upcoming[0]["id"]}).status_code == 200
        assert member.get("/api/me").json()["credits"] == 16
        assert manager.post("/api/studio/close", json={"password": "mauvais"}).json()["detail"] == "ePwWrong"
        r = manager.post("/api/studio/close", json={"password": "motdepasse1"})
        assert r.status_code == 200 and r.json()["refunded"] == 1 and r.json()["sessions"] >= 1
        assert manager.get("/api/studio/dashboard").status_code == 401                       # déconnecté
        assert manager.post("/api/auth/login", json={"email": "ferme@test.dz", "password": "motdepasse1"}).status_code == 401
        assert member.get("/api/me").json()["credits"] == 20                                    # remboursé
        assert not [s for s in member.get("/api/sessions").json() if s["studio_id"] == sid]
        assert not [s for s in member.get("/api/studios").json() if s["id"] == sid]
        row = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["id"] == sid][0]
        assert row["active"] is False and row["closed_at"] and "ferme@test.dz" not in str(row) and "Gérante Fermeture" not in str(row)
        assert row["contact_name"] == "" and row["phone"] == "0550000077"
        with core.SessionLocal() as db:
            assert not db.scalars(select(core.Series).where(core.Series.studio_id == sid, core.Series.is_active)).all()
            cur = [s for s in payouts.overview(db)["studios"] if s["studio_id"] == sid][0]["current"]
            assert cur["amount"] == 1200                         # la présence passée reste due au studio
        with client() as other:
            login(other, "admin@test.dz")
            assert other.post("/api/studio/close", json={"password": "motdepasse1"}).status_code == 403   # réservé aux studios


def test_prelaunch_waitlist(monkeypatch):
    """Pré-lancement : inscriptions à la liste d'attente, création de compte fermée, connexion possible, annonce par e-mail."""
    from app import launch
    with client() as admin, client() as visitor, client() as manager:
        login(admin, "admin@test.dz")
        assert visitor.get("/api/config").json()["prelaunch"] is False
        assert visitor.put("/api/admin/launch/prelaunch", json={"on": True}).status_code == 401
        assert admin.put("/api/admin/launch/prelaunch", json={"on": True}).json()["prelaunch"] is True
        assert visitor.get("/api/config").json()["prelaunch"] is True
        r = visitor.post("/api/auth/register", json={"name": "X", "email": "pre@test.dz", "password": "motdepasse1"})
        assert r.status_code == 403 and r.json()["detail"] == "ePrelaunch"
        login(manager, "studio@test.dz")                                     # les comptes existants se connectent
        sign = lambda **k: visitor.post("/api/launch/signup", json=dict({"email": "attente1@test.dz", "city": "Alger", "kind": "member", "lang": "fr", "consent": True}, **k))
        assert sign(consent=False).status_code == 422 and sign(kind="autre").status_code == 422 and sign(email="pas-un-mail").status_code == 422
        assert sign().status_code == 200 and sign(city="  alger ").status_code == 200          # même adresse : mise à jour
        assert sign(email="Studio.Oran@test.dz", city="Oran", kind="studio", lang="ar", phone="0770 12 34 56").status_code == 200
        assert sign(email="x@test.dz", phone="pas un numéro").json()["detail"] == "badPhone"
        w = launch.wa_number
        assert w("0550 12 34 56") == "+213550123456" and w("+213 550 12 34 56") == "+213550123456" and w("00213 550 12 34 56") == "+213550123456"
        assert w("+213 (0)550 12 34 56") == "+213550123456" and w("06 12 34 56 78", "+33") == "+33612345678" and w("+33 6 12 34 56 78", "+213") == "+33612345678"
        assert w("12") is None and w("abc") is None
        data = admin.get("/api/admin/launch").json()
        assert data["prelaunch"] is True and data["total"] == 2 and data["members"] == 1 and data["studios"] == 1 and data["to_notify"] == 2
        assert {(c["city"], c["member"], c["studio"]) for c in data["cities"]} == {("alger", 1, 0), ("Oran", 0, 1)}
        assert {x["email"] for x in data["list"]} == {"attente1@test.dz", "studio.oran@test.dz"}
        csv_ = admin.get("/api/admin/launch.csv")
        assert csv_.status_code == 200 and "studio.oran@test.dz;+213770123456;Oran;studio;ar" in csv_.text
        assert data["with_phone"] == 1 and [x["phone"] for x in data["list"] if x["email"] == "studio.oran@test.dz"] == ["+213770123456"]
        assert visitor.get("/api/admin/launch.csv").status_code == 401 and manager.get("/api/admin/launch").status_code == 403
        # --- annonce : refusée sans e-mail configuré ; sinon une seule fois par adresse, et seulement si l'envoi a réussi
        assert admin.post("/api/admin/launch/announce").json()["detail"] == "eMailOff"
        sent, fail = [], {"studio.oran@test.dz"}
        monkeypatch.setattr(core.settings.__class__, "mail_enabled", property(lambda self: True))
        monkeypatch.setattr(logic, "send_mail", lambda to, kind, lang, **v: (sent.append((to, kind, lang, v["link"])), to not in fail)[1])
        assert admin.post("/api/admin/launch/announce").json()["queued"] == 2
        assert sorted(s[0] for s in sent) == ["attente1@test.dz", "studio.oran@test.dz"] and all(s[1] == "launch" and s[3].endswith("/#compte") for s in sent)
        assert admin.get("/api/admin/launch").json()["to_notify"] == 1                 # l'envoi en échec reste à faire
        fail.clear(); sent.clear()
        admin.post("/api/admin/launch/announce")
        assert [s[0] for s in sent] == ["studio.oran@test.dz"] and admin.get("/api/admin/launch").json()["to_notify"] == 0
        assert "attente1@test.dz" not in admin.get("/api/admin/logs").text
        rid = [x for x in admin.get("/api/admin/launch").json()["list"] if x["email"] == "attente1@test.dz"][0]["id"]
        assert admin.delete(f"/api/admin/launch/{rid}").status_code == 200 and admin.get("/api/admin/launch").json()["total"] == 1
        # --- ouverture
        assert admin.put("/api/admin/launch/prelaunch", json={"on": False}).json()["prelaunch"] is False
        assert visitor.post("/api/auth/register", json={"name": "X", "email": "pre@test.dz", "password": "motdepasse1"}).status_code == 200


def test_launch_bonus():
    """Offre de lancement : les 10 premières adresses de la liste d'attente ont 10 % de crédits en plus sur leur première formule."""
    from datetime import datetime
    with client() as admin, client() as visitor:
        login(admin, "admin@test.dz")
        assert [logic.launch_bonus_credits(c) for c in (10, 25, 45, 20)] == [1, 3, 5, 2]
        with core.SessionLocal() as db:            # 12 inscrits, du plus ancien au plus récent ; les autres tests n'ont rien de plus ancien
            for i in range(12):
                db.add(core.LaunchSignup(email=f"bonus{i}@test.dz", city="Alger", created_at=datetime(2020, 1, 1, 10, i)))
            db.commit()
        data = admin.get("/api/admin/launch").json()
        ranks = {x["email"]: x["bonus_rank"] for x in data["list"]}
        assert ranks["bonus0@test.dz"] == 1 and ranks["bonus9@test.dz"] == 10 and ranks["bonus10@test.dz"] is None
        admin.put("/api/admin/launch/prelaunch", json={"on": False})
        plans = {p["credits"]: p for p in visitor.get("/api/plans").json()}
        plan = plans.get(25) or list(plans.values())[0]
        extra = logic.launch_bonus_credits(plan["credits"])
        for i in (3, 10):
            with client() as m:
                assert m.post("/api/auth/register", json={"name": f"B{i}", "email": f"BONUS{i}@test.dz", "password": "motdepasse1"}).status_code == 200
                me = m.get("/api/me").json()
                assert ("launch_bonus" in me) == (i == 3)
                assert admin.post("/api/admin/payments/cash", json={"email": f"bonus{i}@test.dz", "plan_id": plan["id"]}).status_code == 200
                me = m.get("/api/me").json()
                assert me["credits"] == plan["credits"] + (extra if i == 3 else 0) and "launch_bonus" not in me
                admin.post("/api/admin/payments/cash", json={"email": f"bonus{i}@test.dz", "plan_id": plan["id"]})   # deuxième formule : pas de bonus
                assert m.get("/api/me").json()["credits"] == 2 * plan["credits"] + (extra if i == 3 else 0)
        row = [x for x in admin.get("/api/admin/launch").json()["list"] if x["email"] == "bonus3@test.dz"][0]
        assert row["bonus_credits"] == extra and admin.get("/api/admin/launch").json()["bonus"]["used"] == 1
        with core.SessionLocal() as db:
            assert db.scalar(select(core.CreditEntry).where(core.CreditEntry.reason == "Offre de lancement : crédits offerts")).delta == extra
