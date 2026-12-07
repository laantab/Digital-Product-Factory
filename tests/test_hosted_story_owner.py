from unittest.mock import patch
import os
from tests.test_auth_phase_a import _FreshDb, app_module
import database


class HostedOwner(_FreshDb):
    def test_private_story_project(self):
        self.register("owner@example.com")
        other = app_module.app.test_client()
        self.register("reader@example.com", client=other)
        guest = app_module.app.test_client()
        with patch.dict(os.environ, {"RENDER": "true", "ADMIN_MODE": "0"}):
            self.assertEqual(guest.get("/").location, "/auth/signin")
            self.assertIn(b"Factory owner sign in", guest.get("/auth/signin").data)
            self.assertEqual(guest.post("/auth/register", json={}).status_code, 403)
            self.assertEqual(guest.post("/generate-product", json={}).status_code, 401)
            with patch.dict(os.environ, {"RENDER": "false"}):
                self.login("reader@example.com", client=other)
            self.assertEqual(other.post("/generate-product", json={}).status_code, 403)
            self.assertEqual(self.login("reader@example.com", client=guest).status_code, 401)
            self.assertEqual(self.login("owner@example.com", client=guest).status_code, 200)
            self.assertIn(b"FACTORY_ADMIN_MODE = true", guest.get("/").data)
            fields = dict(book_mode="children", children_scenes="8", personalized_story="Yes",
                          ebook_title="The Lost Moon", author_brand="Test Author",
                          story_premise="A child helps a firefly find the moon.", include_images="No")
            def start():
                return guest.post("/generate-product", json=dict(product_type="ebook", fields=fields))
            self.assertEqual(start().status_code, 400)
            fields["child_protagonist_name"] = "Pip"
            response = start()
            self.assertEqual(response.status_code, 200, response.data[:300])
            project = database.get_project(response.get_json()["project_id"])
            self.assertEqual(project["data"]["fields"]["child_protagonist_name"], "Pip")
            with patch("services.jobs.dispatch.hand_off"):
                fields["child_protagonist_name"] = ""
                self.assertEqual(guest.post("/ebook/build", json={"fields": fields}).status_code, 400)
                ids = []
                for name in ("Pip", "Jo", "Jo"):
                    fields["child_protagonist_name"] = name
                    result = guest.post("/ebook/build", json={"fields": fields})
                    self.assertEqual(result.status_code, 200, result.data[:200])
                    ids.append(result.get_json()["project_id"])
                    saved = database.get_project(ids[-1])["data"]
                    self.assertEqual(saved["fields"]["chapters"], "8")
                    self.assertEqual(saved["fields"]["child_protagonist_name"], name)
                self.assertNotEqual(ids[0], ids[1])
                self.assertEqual(ids[1], ids[2])

    def test_children_budget(self):
        from services.ebook_factory_pipeline import charge_visual_ai_call
        self.register("owner@example.com")
        with patch.dict(os.environ, {"RENDER":"true"}), patch("services.jobs.dispatch.hand_off"):
            self.login("owner@example.com")
            fields = dict(book_mode="children", story_premise="The moon returns", ebook_title="Moon",
                          author_brand="Test", include_images="Yes", visuals_authorized="true",
                          visual_budget_cap_usd="9", story_budget_confirmation="children-200-v1")
            def start():
                r = self.client.post("/ebook/build",json={"fields":fields})
                self.assertEqual(r.status_code,200,r.data[:200])
                return database.get_project(r.get_json()["project_id"])["data"]
            data = start()
            self.assertEqual(data["paid_visual_ai_grant"]["max_usd"],2)
            self.assertEqual(data["fields"]["visual_budget_cap_usd"],"2.00")
            self.assertTrue(charge_visual_ai_call(data,amount=1.8,purpose="interiors"))
            self.assertTrue(charge_visual_ai_call(data,amount=.2,purpose="cover"))
            self.assertFalse(charge_visual_ai_call(data,amount=.04,purpose="retry"))
            fields.pop("story_budget_confirmation")
            self.assertNotIn("paid_visual_ai_grant",start())
            fields.update(include_images="No",story_budget_confirmation="children-200-v1")
            self.assertNotIn("paid_visual_ai_grant",start())
