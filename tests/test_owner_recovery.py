import hashlib, os, time
from unittest.mock import patch
from tests.test_auth_phase_a import _FreshDb, app_module

class OwnerRecovery(_FreshDb):
    def test_once(self):
        owner = "owner@example.com"
        self.register(owner)
        self.register("other@example.com", client=app_module.app.test_client())
        path = "/auth/signin?recovery=1"
        password = "new-test-password-123"
        data = dict(code="test-code", password=password, confirm=password)
        with patch.dict(os.environ, dict(RENDER="true", FACTORY_RECOVERY_OWNER=owner,
                FACTORY_RECOVERY_DIGEST=hashlib.sha256(b"test-code").hexdigest(),
                FACTORY_RECOVERY_EXPIRY=str(int(time.time()+300)))):
            self.assertEqual(self.login(owner).status_code, 200)
            guest = app_module.app.test_client()
            self.assertEqual(guest.get(path).status_code, 200)
            self.assertEqual(guest.post(path,data=dict(data,code="bad")).status_code,400)
            with patch.dict(os.environ, FACTORY_RECOVERY_EXPIRY="1"):
                self.assertEqual(guest.post(path,data=data).status_code,400)
            with patch.dict(os.environ, FACTORY_RECOVERY_OWNER="other@example.com"):
                self.assertEqual(guest.post(path,data=data).status_code,403)
            self.assertEqual(guest.post(path,data=data).status_code,303)
            self.assertEqual(guest.post(path,data=data).status_code,400)
            self.assertEqual(self.client.get("/").status_code,302)
            self.assertEqual(self.login(owner).status_code,401)
            self.assertEqual(self.login(owner,password).status_code,200)

    def test_first_owner_invitation(self):
        import database
        path = "/auth/signin?recovery=1"
        password = "first-owner-test-123"
        data = dict(code="test-invite", password=password, confirm=password)
        digest = hashlib.sha256(b"test-invite").hexdigest()
        with patch.dict(os.environ, dict(RENDER="true", FACTORY_RECOVERY_OWNER="first@example.com",
                FACTORY_RECOVERY_DIGEST=digest, FACTORY_RECOVERY_EXPIRY=str(int(time.time()+300)))):
            self.assertEqual(self.client.post(path,data=data).status_code,403)
            os.environ["FACTORY_FIRST_OWNER_DIGEST"] = digest
            response = self.client.post(path,data=data,follow_redirects=True)
            self.assertIn(b"Password saved",response.data)
            self.assertEqual(self.login("first@example.com",password).status_code,200)
            self.assertEqual(self.client.get("/").status_code,200)
            self.assertEqual(self.client.post(path,data=data).status_code,400)
            self.assertEqual(database.count_users(),1)

    def test_invitation_cannot_replace_existing_owner(self):
        self.register("existing@example.com")
        digest = hashlib.sha256(b"invite").hexdigest()
        with patch.dict(os.environ, dict(RENDER="true", FACTORY_RECOVERY_OWNER="new@example.com",
                FACTORY_RECOVERY_DIGEST=digest, FACTORY_FIRST_OWNER_DIGEST=digest,
                FACTORY_RECOVERY_EXPIRY=str(int(time.time()+300)))):
            response = self.client.post("/auth/signin?recovery=1",data=dict(code="invite",
                password="new-password-123",confirm="new-password-123"))
            self.assertEqual(response.status_code,403)
            self.assertIn(b"Password was not saved",response.data)
