import copy
import io
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gemini_extractor as extractor

check_images = extractor.check_images


LISTING = 4636974806
SKU = "BLFL2"
HEADERS = {"X-Orderify-Key": "test-key"}


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.dict("os.environ", {"OPENAI_API_KEY": "test-openai"}).start()
        self.inventory = {key: [] for key in extractor.INVENTORY_FIELDS}
        self.inventory.update(price_on_property=[1], quantity_on_property=[1], sku_on_property=[1])
        self.inventory["products"] = [
            {"sku": "", "property_values": [{"property_id": 1, "values": [style]}],
             "offerings": [{"price": {"amount": amount, "divisor": 100}, "quantity": index + 2,
                            "is_enabled": bool(index), "readiness_state_id": 7 + index}]}
            for index, (style, amount) in enumerate([("No strap", 2865), ("Rotate&Detach", 2499)])
        ]
        self.listing = {"listing_id": LISTING, "shop_id": 4, "title": "Case", "shipping_profile_id": 5}
        self.calls = []
        photo = io.BytesIO()
        Image.new("RGB", extractor.SIZE, "blue").save(photo, "PNG")
        self.png = photo.getvalue()
        self.first = (b"single reference", "image/png")
        self.download = patch.object(extractor, "download_photo", return_value=self.first).start()
        def checked(stage, *images, meter, **kwargs):
            meter(stage, "0.001")
            return True if stage == "eligibility" else (True, ["BLFL2", "FLO"])

        def generated(*args, meter, **kwargs):
            meter("generation", "0.04")
            return self.png

        self.check = patch.object(extractor, "check_images", side_effect=checked).start()
        self.generate = patch.object(extractor, "generate_image", side_effect=generated).start()
        self.cache = Mock()
        self.key = "test-key"
        self.app_secret = None
        self.client = TestClient(self.app())
        self.base = f"/gemini-extractor/{LISTING}"

    def app(self):
        app = FastAPI()
        app.include_router(extractor.make_router(
            etsy_request=lambda *args, **kwargs: self.etsy(*args, **kwargs),
            shop_id=lambda: 4, api_key=lambda: self.key, app_secret=lambda: self.app_secret,
            invalidate_inventory=self.cache,
        ))
        return app

    def etsy(self, method, path, **kwargs):
        self.calls.append((method, path))
        if method == "PUT":
            self.inventory = copy.deepcopy(kwargs["json_data"])
            return Mock(status_code=200), {}
        if path.endswith("/images"):
            return Mock(status_code=200), {"results": [
                {"rank": 2, "listing_image_id": 71, "url_fullxfull": "second"},
                {"rank": 1, "listing_image_id": 70, "url_fullxfull": "first"},
            ]}
        if path == "/shops/4/listings":
            return Mock(status_code=200), {"results": [copy.deepcopy(self.listing)]}
        data = self.inventory if path.endswith("/inventory") else self.listing
        return Mock(status_code=200), copy.deepcopy(data)

    def job(self, **kwargs):
        response = self.client.post(self.base + "/prepare", headers=HEADERS, **kwargs)
        self.assertEqual(response.status_code, 202)
        job_id = response.json()["job_id"]
        for _ in range(50):
            job = self.client.get(self.base + "/jobs/" + job_id, headers=HEADERS).json()
            if job["state"] in {"ready", "blocked", "failed"}:
                return job
            time.sleep(.01)
        self.fail("Préparation bloquée")

    def apply(self, job, sku=SKU, **extra):
        return self.client.post(self.base + "/apply", headers=HEADERS, json={
            "job_id": job["job_id"], "sku": sku, "inventory_sha256": job["inventory_sha256"],
            "texture_sha256": job["texture_sha256"], "expected_after_sha256": extractor.inventory_hash(
                extractor.target_inventory(job["inventory"], sku)), **extra,
        }).json()

    def test_auth_is_fail_closed_and_never_charges(self):
        self.assertEqual(self.client.post(self.base + "/prepare").status_code, 401)
        self.key = ""
        self.assertEqual(self.client.post(self.base + "/prepare", headers=HEADERS).status_code, 503)
        self.assertEqual(self.calls, [])
        self.generate.assert_not_called()

    def test_custom_cover_uses_labeled_photo_of_the_exact_transaction(self):
        path = "/gemini-extractor/custom-cover/9/42/front"
        def transaction(identifier, color):
            return {"transaction_id": identifier, "sku": "CUSTO1", "variations": [
                {"formatted_name": "Back cover image", "formatted_value": f"https://i.etsystatic.com/{color}-back"},
                {"formatted_name": "Front cover image", "formatted_value": f"https://i.etsystatic.com/{color}-front"},
            ]}
        rows = [transaction(41, "red"), transaction(42, "blue")]
        with patch.object(self, "etsy", return_value=(Mock(status_code=200), {"transactions": rows})) as etsy:
            self.assertEqual(self.client.get(path).status_code, 401)
            etsy.assert_not_called()
            pdf = b"%PDF-1.7\nBinary cover attachment"
            with patch.object(extractor, "download_etsy_attachment", return_value=pdf) as download:
                response = self.client.get(path, headers=HEADERS)
                download.assert_called_once_with("https://i.etsystatic.com/blue-front")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, pdf)
            self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            etsy.assert_called_once_with("GET", "/shops/4/receipts/9")
            self.download.assert_not_called()
            rows[1]["variations"].pop()
            self.assertEqual(self.client.get(path, headers=HEADERS).status_code, 404)
            self.download.assert_not_called()

    def test_short_sku_capability_requires_auth_without_accessing_etsy(self):
        path = self.base + "/capabilities"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertTrue(self.client.get(path, headers=HEADERS).json()["short_sku"])
        self.assertEqual(self.calls, [])
        self.generate.assert_not_called()

    def test_multiple_listings_prepare_concurrently_with_a_capacity_limit(self):
        release = threading.Event()
        all_started = threading.Barrier(extractor.MAX_ACTIVE_LISTINGS + 1)

        def generate(*args, **kwargs):
            all_started.wait(timeout=5)
            release.wait(timeout=5)
            return self.png

        self.generate.side_effect = generate
        job_paths = []
        try:
            for listing_id in range(LISTING, LISTING + extractor.MAX_ACTIVE_LISTINGS):
                base = f"/gemini-extractor/{listing_id}"
                response = self.client.post(base + "/prepare", headers=HEADERS)
                self.assertEqual(response.status_code, 202)
                job_paths.append(base + "/jobs/" + response.json()["job_id"])
            all_started.wait(timeout=5)
            extra = LISTING + extractor.MAX_ACTIVE_LISTINGS
            response = self.client.post(f"/gemini-extractor/{extra}/prepare", headers=HEADERS)
            self.assertEqual(response.status_code, 429)
        finally:
            release.set()
        for path in job_paths:
            for _ in range(50):
                result = self.client.get(path, headers=HEADERS).json()
                if result["state"] == "ready":
                    break
                time.sleep(.01)
            self.assertEqual(result["state"], "ready")

    def test_missing_catalog_only_returns_fully_blank_active_inventory(self):
        path = "/gemini-extractor/missing"
        self.assertEqual(self.client.get(path).status_code, 401)
        result = self.client.get(path, headers=HEADERS).json()
        self.assertEqual(result["count_active"], 1)
        self.assertEqual(result["count_missing"], 1)
        self.assertEqual(result["listings"][0]["listing_id"], LISTING)

        self.inventory["products"][0]["sku"] = "ABC"
        result = self.client.get(path, headers=HEADERS).json()
        self.assertEqual(result["count_missing"], 0)
        self.assertEqual(result["incompatible_listing_ids"], [LISTING])

    def test_existing_etsy_app_can_sign_preparation_with_mockify_key(self):
        self.key = ""
        self.app_secret = "etsy-application-test-secret"
        path = self.base + "/prepare"
        timestamp = str(int(time.time()))
        nonce = "b" * 32
        provided = "mockify-test-key"
        signature = extractor.request_signature(
            self.app_secret, timestamp, nonce, "POST", path, b"", provided,
        )
        headers = {"X-Orderify-Timestamp": timestamp, "X-Orderify-Nonce": nonce,
                   "X-Orderify-Signature": signature, "X-Orderify-OpenAI-Key": provided}
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            self.assertEqual(self.client.post(path, headers={**headers, "X-Orderify-OpenAI-Key": "changed"}).status_code, 401)
            self.assertEqual(self.client.post(path, headers=headers).status_code, 202)
            self.assertEqual(self.client.post(path, headers=headers).status_code, 401)
            for _ in range(50):
                if self.generate.called:
                    break
                time.sleep(.01)
            self.assertEqual(self.generate.call_args.kwargs["key"], provided)

    def test_single_case_acceptance_and_apply_preserve_variables(self):
        job = self.job()
        self.assertEqual(job["state"], "ready")
        self.assertEqual(job["sku_candidates"], ["BLFL2", "FLO"])
        self.assertEqual(job["cost_usd"], {"eligibility": "0.001", "generation": "0.04", "similarity": "0.001"})
        self.download.assert_called_once_with("first")
        self.assertEqual([call.args[0] for call in self.check.call_args_list], ["eligibility", "similarity"])
        self.assertEqual(self.apply(job)["outcome"], "applied")
        before = job["inventory"]
        self.assertEqual(self.inventory, extractor.target_inventory(before, SKU))
        for original, updated in zip(before["products"], self.inventory["products"]):
            self.assertEqual({**original, "sku": SKU}, updated)
        self.cache.assert_called_once_with(LISTING)
        # Render restarted: the journal still has enough facts to verify, never write.
        self.client = TestClient(self.app())
        self.assertEqual(self.apply(job, reconcile=True)["outcome"], "applied")
        self.assertEqual(len([call for call in self.calls if call[0] == "PUT"]), 1)

    def test_multiple_cases_stops_before_generation(self):
        self.check.side_effect = None
        self.check.return_value = False
        self.assertEqual(self.job()["state"], "blocked")
        self.generate.assert_not_called()
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def configure_board(self, reject_mapping=False):
        image = Image.new("RGB", (360, 240), "gold")
        image.paste("teal", (180, 0, 360, 240))
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        chart = (buffer.getvalue(), "image/png")
        original = self.etsy

        def photos(method, path, **kwargs):
            response, data = original(method, path, **kwargs)
            if path.endswith("/images"):
                data["results"].append({"rank": 3, "listing_image_id": 72, "url_fullxfull": "chart"})
            return response, data

        self.etsy = photos
        self.download.side_effect = lambda url: chart if url == "chart" else self.first
        choices = [
            {"number": 2, "left": 550, "top": 100, "right": 900, "bottom": 900},
            {"number": 1, "left": 100, "top": 100, "right": 450, "bottom": 900},
        ]
        def decide(stage, photo, *others, **kwargs):
            if stage == "eligibility":
                return "multiple"
            if stage == "board":
                return choices if photo == chart else None
            if stage == "mapping":
                self.assertEqual(kwargs["labels"], ["Planche numérotée", "Choix n°1", "Choix n°2"])
                return not reject_mapping
            return True, ["VYG"]
        self.check.side_effect = decide

    def test_find_later_chart_and_generate_in_label_order_keep_existing_sku(self):
        self.configure_board()
        for product in self.inventory["products"]:
            product["sku"] = "VYG"
        job = self.job()
        self.assertEqual(job["state"], "ready")
        self.assertEqual(job["existing_sku"], "VYG")
        self.assertEqual(list(job["texture_manifest"]), ["1", "2"])
        self.assertNotIn("png_base64", job)
        self.assertEqual([call.args[0] for call in self.download.call_args_list], ["first", "second", "chart"])
        colors = set()
        for call in self.generate.call_args_list:
            with Image.open(io.BytesIO(call.args[0][0])) as crop:
                colors.add(crop.getpixel((0, 0)))
        self.assertEqual(colors, {(255, 215, 0), (0, 128, 128)})
        texture = self.client.get(self.base + "/jobs/" + job["job_id"] + "/textures/2",
                                  headers=HEADERS)
        self.assertEqual(texture.json()["number"], 2)
        self.assertEqual(self.apply(job, sku="VYG")["outcome"], "applied")
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_new_series_gets_one_base_sku_on_etsy(self):
        self.configure_board()
        job = self.job()
        self.assertEqual(self.apply(job, sku="VYG")["outcome"], "applied")
        self.assertEqual({row["sku"] for row in self.inventory["products"]}, {"VYG"})
        self.assertEqual(sum(method == "PUT" for method, _ in self.calls), 1)

    def test_forced_second_photo_does_not_scan_other_photos_or_generate_on_rejection(self):
        self.configure_board()
        job = self.job(json={"existing_textures": [], "board_photo": 2})
        self.assertEqual(job["state"], "blocked")
        self.assertIn("Photo 2 imposée", job["message"])
        self.assertEqual([call.args[0] for call in self.download.call_args_list], ["first", "second"])
        self.assertFalse(any(call.args[0] == "eligibility" for call in self.check.call_args_list))
        self.generate.assert_not_called()

    def test_existing_base_only_generates_missing_motifs(self):
        self.configure_board()
        for product in self.inventory["products"]:
            product["sku"] = "VYG"
        job = self.job(json={"existing_textures": ["VYG1", "OTH1"]})
        self.assertEqual(job["state"], "ready")
        self.assertEqual(list(job["texture_manifest"]), ["2"])
        self.generate.assert_called_once()
        self.assertEqual(self.apply(job, sku="VYG")["outcome"], "applied")
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_chart_rejected_before_generating_if_visual_mapping_is_uncertain(self):
        self.configure_board(reject_mapping=True)
        self.assertEqual(self.job()["state"], "blocked")
        self.generate.assert_not_called()
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_chart_requires_every_number_exposed_by_etsy(self):
        self.configure_board()
        self.inventory["products"][0]["property_values"].append(
            {"property_id": 2, "property_name": "Choose your Case style", "values": ["3"]},
        )
        self.assertEqual(self.job()["state"], "blocked")
        self.generate.assert_not_called()

    def test_nine_choice_reference_crop_keeps_numbers_five_and_six_distinct(self):
        import tempfile
        path = Path(tempfile.gettempdir()) / "codex-clipboard-57592f45-42f7-46ac-a7a4-543ef2847f4a.png"
        if not path.is_file():
            self.skipTest("Planche exemple non présente sur ce poste")
        cuts = []
        for row, (top, bottom) in enumerate([(255, 465), (520, 713), (772, 972)]):
            for col, (left, right) in enumerate([(165, 315), (439, 585), (710, 857)]):
                cuts.append(dict(number=row * 3 + col + 1, left=left, right=right, top=top, bottom=bottom))
        crops = extractor.chart_crops((path.read_bytes(), "image/png"), list(reversed(cuts)))
        self.assertEqual(list(crops), list(range(1, 10)))
        with Image.open(io.BytesIO(crops[5][0])) as five, Image.open(io.BytesIO(crops[6][0])) as six:
            red5, green5, _ = five.resize((1, 1)).getpixel((0, 0))
            red6, green6, _ = six.resize((1, 1)).getpixel((0, 0))
        self.assertGreater(red5, green5)  # cream/yellow topo
        self.assertGreater(green6, red6)  # teal floral

    def test_pink_badge_grid_finds_the_nine_star_reference_crops(self):
        import tempfile
        path = Path(tempfile.gettempdir()) / "codex-clipboard-35682a34-f68c-4508-965f-77c52f09242c.png"
        if not path.is_file():
            self.skipTest("Planche étoilée non présente sur ce poste")
        photo = (path.read_bytes(), "image/png")
        choices = extractor.grid_board_choices(photo)
        self.assertIsNotNone(choices)
        crops = extractor.chart_crops(photo, choices)
        self.assertEqual(list(crops), list(range(1, 10)))
        with Image.open(io.BytesIO(crops[3][0])) as three:
            red, green, blue = three.resize((1, 1)).getpixel((0, 0))
        self.assertGreater(red, blue)
        self.assertGreater(red, green)

    def test_numbered_grid_is_still_visually_verified_and_has_same_photo_fallback(self):
        self.configure_board()
        original_download = self.download.side_effect
        original_check = self.check.side_effect
        chart = original_download("chart")
        self.download.side_effect = lambda url: chart if url == "second" else original_download(url)
        photos_checked = []
        def verify(stage, photo, *others, **kwargs):
            if stage == "mapping":
                photos_checked.append(photo)
                return len(photos_checked) > 1
            return original_check(stage, photo, *others, **kwargs)
        self.check.side_effect = verify
        choices = original_check("board", chart)
        with patch.object(extractor, "grid_board_choices", return_value=choices):
            job = self.job()
        self.assertEqual(job["state"], "ready")
        self.assertEqual(photos_checked, [chart, chart])
        self.assertEqual([call.args[0] for call in self.download.call_args_list], ["first", "second"])

    def test_existing_or_partial_sku_never_calls_openai(self):
        self.inventory["products"][1]["sku"] = "Already there"
        self.assertEqual(self.job()["state"], "blocked")
        self.download.assert_not_called()
        self.check.assert_not_called()

    def test_single_missing_png_keeps_existing_sku_and_inventory(self):
        sku = "Book-7"
        for product in self.inventory["products"]:
            product["sku"] = sku
        initial = copy.deepcopy(self.inventory)
        job = self.job(json={"existing_textures": ["OTHER"]})
        self.assertEqual(job["state"], "ready")
        self.assertEqual(job["existing_sku"], sku)
        self.generate.assert_called_once()
        other = self.client.post(self.base + "/apply", headers=HEADERS, json={
            "job_id": job["job_id"], "sku": "OTHER", "inventory_sha256": job["inventory_sha256"],
            "texture_sha256": job["texture_sha256"], "expected_after_sha256": job["inventory_sha256"],
        })
        self.assertEqual(other.status_code, 422)
        self.assertEqual(self.apply(job, sku=sku)["outcome"], "applied")
        self.assertEqual(self.inventory, initial)
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))
        self.cache.assert_not_called()

    def test_single_existing_png_is_not_generated_again(self):
        for product in self.inventory["products"]:
            product["sku"] = "Book-7"
        job = self.job(json={"existing_textures": ["BOOK7"]})
        self.assertEqual(job["state"], "blocked")
        self.assertEqual(job["available_sku"], "Book-7")
        self.assertIn("existe déjà", job["message"])
        self.generate.assert_not_called()

    def test_nine_workers_overlap_and_keep_the_original_numbering(self):
        started = threading.Barrier(9)
        crops = {number: (bytes([number]), "image/png") for number in range(1, 10)}
        def generate(crop, *_args, **_kwargs):
            started.wait(timeout=5)
            return crop[0] + b"png"
        def verify(stage, crop, png, **kwargs):
            self.assertEqual(png[0], crop[0] + b"png")
            return True, ["VYG"]
        self.generate.side_effect = generate
        self.check.side_effect = verify
        result = extractor.build_numbered_textures(
            crops, "prompt", key="test", meter=Mock(), progress=Mock(), workers=9,
        )
        self.assertEqual(list(result), list(range(1, 10)))
        self.assertEqual([entry[0][0] for entry in result.values()], list(range(1, 10)))

    def test_rejected_texture_stops_queuing_new_generations(self):
        release_checks = threading.Barrier(2)
        crops = {number: (bytes([number]), "image/png") for number in range(1, 6)}
        self.generate.side_effect = lambda crop, *_args, **_kwargs: crop[0]
        def verify(stage, crop, png, **kwargs):
            release_checks.wait(timeout=5)
            return False, []
        self.check.side_effect = verify
        with self.assertRaises(extractor.PatternRejected):
            extractor.build_numbered_textures(
                crops, "prompt", key="test", meter=Mock(), progress=Mock(), workers=2,
            )
        self.assertEqual(self.generate.call_count, 4)
        self.assertTrue(all(call.args[0][0] in {b"\x01", b"\x02"} for call in self.generate.call_args_list))

    def test_verifier_error_resumes_without_regenerating_billed_png(self):
        self.configure_board()
        original = self.check.side_effect
        fail = True
        def verify(stage, photo, *others, **kwargs):
            if stage != "similarity":
                return original(stage, photo, *others, **kwargs)
            if fail:
                raise ValueError("Vérification IA interrompue : réponse trop longue")
            return True, ["VYG"], "none"
        self.check.side_effect = verify
        first = self.job()
        self.assertEqual(first["state"], "failed")
        self.assertIn("réponse trop longue", first["message"])
        self.assertIn("PNG à revérifier", first["message"])
        fail = False
        second = self.job()
        self.assertEqual(second["state"], "ready")
        self.assertEqual(second["job_id"], first["job_id"])
        self.assertEqual(self.generate.call_count, 2)

    def test_only_rejected_motif_gets_corrective_retry_and_batch_can_resume(self):
        self.configure_board()
        original_check = self.check.side_effect
        attempted = []
        block_teal = True
        lock = threading.Lock()

        def verify(stage, photo, *others, **kwargs):
            if stage != "similarity":
                return original_check(stage, photo, *others, **kwargs)
            with Image.open(io.BytesIO(photo[0])) as crop:
                teal = crop.getpixel((0, 0)) == (0, 128, 128)
            with lock:
                attempted.append(teal)
            if teal and block_teal:
                return False, [], "palette"
            return True, ["VYG"], "none"

        self.check.side_effect = verify
        first = self.job()
        self.assertEqual(first["state"], "blocked")
        self.assertIn("couleurs trop différentes", first["message"])
        self.assertIn("1 motif(s) validé(s)", first["message"])
        self.assertEqual(attempted.count(False), 1)
        self.assertEqual(attempted.count(True), 2)
        self.assertTrue(any("background hue" in call.args[1] for call in self.generate.call_args_list))
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))
        block_teal = False
        second = self.job()
        self.assertEqual(second["job_id"], first["job_id"])
        self.assertEqual(second["state"], "ready")
        self.assertEqual(list(second["texture_manifest"]), ["1", "2"])
        self.assertEqual(attempted.count(False), 1)
        self.assertEqual(attempted.count(True), 3)

    def test_openai_respects_rate_limit_but_does_not_retry_quota(self):
        limited = Mock(status_code=429, headers={"Retry-After": "1"})
        limited.json.return_value = {"error": {"code": "rate_limit_exceeded"}}
        good = Mock(status_code=200)
        quota = Mock(status_code=429)
        quota.json.return_value = {"error": {"code": "insufficient_quota"}}
        for response, expected in ((limited, 2), (quota, 1), (Mock(status_code=503), 1)):
            with patch.object(extractor, "openai_connection") as connection, \
                    patch.object(extractor.time, "sleep") as pause, \
                    patch.object(extractor, "_RATE_LIMIT_UNTIL", 0):
                session = connection.return_value.__enter__.return_value
                session.post.side_effect = [response, good]
                if expected == 2:
                    self.assertIs(extractor._openai("images/edits", key="test"), good.json.return_value)
                    pause.assert_called_once()
                else:
                    with self.assertRaises(extractor.OpenAIError):
                        extractor._openai("images/edits", key="test")
                self.assertEqual(session.post.call_count, expected)

    def test_changed_photo_or_inventory_blocks_before_write(self):
        for change in ("photo", "inventory"):
            with self.subTest(change=change):
                job = self.job()
                if change == "photo":
                    self.download.return_value = (b"new image", "image/png")
                else:
                    self.inventory["products"][0]["offerings"][0]["quantity"] += 1
                self.assertEqual(self.apply(job)["outcome"], "not_applied")
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_checker_rejection_never_returns_png(self):
        self.check.side_effect = [True, (False, [])]
        job = self.job()
        self.assertEqual(job["state"], "blocked")
        self.assertNotIn("png_base64", job)

    def test_cost_uses_reported_text_image_and_cached_token_counts(self):
        image_usage = {"input_tokens": 1300, "output_tokens": 2000,
                       "input_tokens_details": {"text_tokens": 300, "image_tokens": 1000}}
        self.assertEqual(extractor.cost_from_usage("generation", extractor.IMAGE_MODEL, image_usage), "0.0695")
        luna_usage = {"input_tokens": 2000, "output_tokens": 100,
                      "input_tokens_details": {"cached_tokens": 1000}}
        from decimal import Decimal
        self.assertEqual(Decimal(extractor.cost_from_usage("similarity", extractor.CHECKER_MODEL, luna_usage)),
                         Decimal("0.00034"))
        self.assertIsNone(extractor.cost_from_usage("generation", "unknown", image_usage))
        self.assertIsNone(extractor.cost_from_usage("generation", extractor.IMAGE_MODEL,
                                                   {**image_usage, "input_tokens_details": {}}))

    def test_similarity_filters_sku_suggestions_without_an_extra_request(self):
        response = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text",
             "text": '{"accepted":true,"sku_candidates":["BLFL2","BLO","BLFL2","flw","LONGNAME"]}'},
        ]}]}
        with patch.object(extractor, "_openai", return_value=response) as openai:
            accepted, codes = check_images("similarity", self.first, (self.png, "image/png"))
        self.assertTrue(accepted)
        self.assertEqual(codes, ["BLFL2", "BLO"])
        openai.assert_called_once()

    def test_definitive_etsy_rejection_requires_readback(self):
        job = self.job()
        original = self.etsy
        self.etsy = lambda method, path, **kwargs: (
            (Mock(status_code=422), {}) if method == "PUT" else original(method, path, **kwargs)
        )
        self.assertEqual(self.apply(job)["outcome"], "not_applied")
        self.assertEqual(self.apply(job, reconcile=True)["outcome"], "not_applied")

    def test_reconcile_cancels_an_apply_that_never_reached_the_backend(self):
        job = self.job()
        self.assertEqual(self.apply(job, reconcile=True)["outcome"], "not_applied")
        self.assertIn("detail", self.apply(job))  # a delayed original apply is refused
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_lost_etsy_response_with_unchanged_inventory_is_not_proof_of_failure(self):
        job = self.job()
        original = self.etsy

        def disconnected(method, path, **kwargs):
            if method == "PUT":
                raise TimeoutError
            return original(method, path, **kwargs)

        self.etsy = disconnected
        self.assertEqual(self.apply(job)["outcome"], "uncertain")

    def test_photo_fixtures_when_available(self):
        # Actual visual judgment is tested after deployment; offline fixtures
        # exercise format decoding, using the tester's attached files if present.
        names = ["codex-clipboard-87ee6ecc-25d7-4120-afac-e745e675044c.png",
                 "codex-clipboard-025134d1-9f6b-4a3f-87ea-da55f26332fa.png"]
        import tempfile
        files = [Path(tempfile.gettempdir()) / name for name in names]
        if not all(path.exists() for path in files):
            self.skipTest("Captures du chat non présentes sur ce poste")
        for path in files:
            self.assertTrue(extractor.inspect_image(path.read_bytes()).startswith("image/"))
