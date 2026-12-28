"""Tests for Phase 1 reproducibility, security, and bug fixes."""

import ast
import csv
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pandas as pd
from PIL import Image

import serpent_utils

ROOT = Path(__file__).resolve().parent.parent


class TestConfigAndScripts(unittest.TestCase):
    def test_requirements_edge_has_real_newlines_and_onnx(self):
        raw = (ROOT / "requirements-edge.txt").read_text(encoding="utf-8")
        self.assertNotIn("\\n", raw)
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        self.assertTrue(any(line.startswith("onnx>=") for line in lines))
        self.assertTrue(any(line.startswith("onnxruntime>=") for line in lines))
        self.assertTrue(any(line.startswith("torch>=") for line in lines))

    def test_requirements_streamlit_supports_width_stretch(self):
        lines = [
            line.strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("streamlit>=")
            or line.strip().startswith("streamlit==")
        ]
        self.assertEqual(len(lines), 1)
        self.assertIn("streamlit>=1.49", lines[0])

    def test_windows_batch_scripts_fixed(self):
        setup_bat = (ROOT / "RUN_SETUP_AND_DOWNLOAD.bat").read_text(encoding="utf-8")
        self.assertIn('cd /d "%~dp0"', setup_bat)
        self.assertIn("--target-per-species 5", setup_bat)
        self.assertNotIn("--per-species 5", setup_bat)

        edge_bat = (ROOT / "TRAIN_EDGE_MODEL.bat").read_text(encoding="utf-8")
        mobilenet_bat = (ROOT / "TRAIN_MOBILENETV4.bat").read_text(encoding="utf-8")
        self.assertNotEqual(edge_bat, mobilenet_bat)
        self.assertIn("requirements-edge.txt", edge_bat)
        self.assertIn("export_edge_model.py", edge_bat)
        self.assertIn("train_mobilenetv4.py", edge_bat)


class TestStaticCodeContracts(unittest.TestCase):
    def test_all_python_files_parse_and_have_no_unused_imports(self):
        py_files = sorted(ROOT.glob("*.py"))
        self.assertGreaterEqual(len(py_files), 6)
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            imported = {}
            used = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported[alias.asname or alias.name.split(".")[0]] = node.lineno
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        imported[alias.asname or alias.name] = node.lineno
                elif isinstance(node, ast.Name):
                    used.add(node.id)
            unused = sorted((name, ln) for name, ln in imported.items() if name not in used)
            self.assertEqual(unused, [], f"Unused imports in {path.name}: {unused}")

    def test_safe_torch_load_uses_weights_only(self):
        for name in ("app.py", "export_edge_model.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"), filename=name)
            calls = []
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "load"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "torch"
                ):
                    calls.append(node)
            self.assertTrue(calls, f"Expected torch.load call in {name}")
            for call in calls:
                kw = {k.arg: k.value for k in call.keywords}
                self.assertIn("weights_only", kw, f"Missing weights_only in {name}")
                self.assertIsInstance(kw["weights_only"], ast.Constant)
                self.assertIs(kw["weights_only"].value, True)

    def test_shared_utils_used_across_modules(self):
        for name in ("app.py", "train_mobilenetv4.py", "download_species_images.py"):
            src = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("from serpent_utils import", src, f"{name} must import serpent_utils")

    def test_stale_image_hash_and_tfidf_score_wired_in_app(self):
        app_src = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn('st.session_state.get("image_query_hash") != current_hash', app_src)
        self.assertIn('st.session_state.pop("image_results", None)', app_src)
        self.assertIn("if sims[i] >= min_score", app_src)
        self.assertIn("similarity", app_src)


class TestSerpentUtils(unittest.TestCase):
    def test_norm_name_canonicalization(self):
        self.assertEqual(serpent_utils.norm_name("Naja naja"), "naja_naja")
        self.assertEqual(serpent_utils.norm_name("  Echis   carinatus sochureki! "), "echis_carinatus_sochureki")
        self.assertEqual(serpent_utils.norm_name("Bungarus-caeruleus"), "bungarus_caeruleus")
        self.assertEqual(serpent_utils.norm_name("___"), "")

    def test_find_species_folder_matches_mixed_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Snake_Images"
            existing = root / "Bungarus_Caeruleus"
            existing.mkdir(parents=True)
            found = serpent_utils.find_species_folder(root, "bungarus caeruleus", create=True)
            self.assertEqual(found, existing)
            self.assertEqual(len(list(root.iterdir())), 1)

            created = serpent_utils.find_species_folder(root, "Naja naja", create=True)
            self.assertEqual(created, root / "naja_naja")
            self.assertTrue(created.is_dir())

            with self.assertRaises(ValueError):
                serpent_utils.find_species_folder(root, "   ", create=True)

    def test_list_species_images_recursive_sorted_and_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "naja_naja"
            nested = folder / "sub"
            nested.mkdir(parents=True)
            (folder / "b.jpg").write_bytes(b"b")
            (folder / "notes.txt").write_text("ignore", encoding="utf-8")
            (nested / "a.png").write_bytes(b"a")
            (nested / "c.WEBP").write_bytes(b"c")

            imgs = serpent_utils.list_species_images(folder)
            self.assertEqual(
                [p.relative_to(folder).as_posix() for p in imgs],
                ["b.jpg", "sub/a.png", "sub/c.WEBP"],
            )
            self.assertEqual(len(serpent_utils.list_species_images(folder, limit=2)), 2)

    def test_load_rgb_image_applies_exif_orientation(self):
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "rotated.jpg"
            # Non-square image (width=40, height=20) with EXIF Orientation=6 (rotate 90 CW)
            img = Image.new("RGB", (40, 20), color=(255, 0, 0))
            exif = Image.Exif()
            exif[274] = 6  # Orientation tag
            img.save(img_path, format="JPEG", exif=exif.tobytes())

            loaded = serpent_utils.load_rgb_image(img_path)
            self.assertEqual(loaded.mode, "RGB")
            self.assertEqual(loaded.size, (20, 40))

    def test_resolve_safe_subpath_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "app"
            pending = base / "pending_uploads"
            sub = pending / "sid_1"
            sub.mkdir(parents=True)
            target = sub / "snake.jpg"
            target.write_bytes(b"ok")

            resolved = serpent_utils.resolve_safe_subpath(
                base, "pending_uploads/sid_1/snake.jpg", required_subdir=pending
            )
            self.assertEqual(resolved, target.resolve())

            for bad in (
                "",
                "../outside.jpg",
                "pending_uploads/../../outside.jpg",
                "data/secret.xlsx",
                str(target.resolve()),
                "pending_uploads",
                "pending_uploads_evil/x.jpg",
            ):
                self.assertIsNone(
                    serpent_utils.resolve_safe_subpath(base, bad, required_subdir=pending),
                    f"Expected path to be rejected: {bad!r}",
                )

    def test_sanitize_csv_cell(self):
        for dangerous in ("=CMD()", "+1+1", "-10", "@SUM(A1)", "\tcmd", "\rcmd"):
            sanitized = serpent_utils.sanitize_csv_cell(dangerous)
            self.assertTrue(sanitized.startswith("'"), f"Not escaped: {dangerous!r}")
        self.assertEqual(serpent_utils.sanitize_csv_cell("Indian cobra"), "Indian cobra")

    def test_atomic_write_csv_and_no_double_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "pending.csv"
            fields = ["id", "note"]
            serpent_utils.atomic_write_csv(
                csv_path, fields, [{"id": "1", "note": "=bad"}], sanitize=True
            )
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows, [{"id": "1", "note": "'=bad"}])

            # Updating without re-sanitizing preserves single leading quote
            serpent_utils.atomic_write_csv(csv_path, fields, rows, sanitize=False)
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows_after = list(csv.DictReader(handle))
            self.assertEqual(rows_after, [{"id": "1", "note": "'=bad"}])

    def test_atomic_save_with_backup_preserves_original_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            wb_path = data_dir / "species.xlsx"
            book = openpyxl.Workbook()
            ws = book.active
            ws.title = "Snake Reference"
            ws.append(["Common name", "Scientific name"])
            ws.append(["Indian cobra", "Naja naja"])
            book.save(wb_path)

            def failing_save(tmp_path):
                tmp_path.write_bytes(b"corrupt")
                raise RuntimeError("disk error")

            with self.assertRaises(RuntimeError):
                serpent_utils.atomic_save_with_backup(wb_path, failing_save)

            # Original workbook remains intact and readable
            check = openpyxl.load_workbook(wb_path)
            self.assertEqual(check["Snake Reference"].max_row, 2)
            # Backup was created
            backups = list((data_dir / "backups").glob("species_*.xlsx"))
            self.assertEqual(len(backups), 1)


class TestAppApprovalFlow(unittest.TestCase):
    """Test approve_pending logic extracted from app.py using a temp workbook."""

    def _load_approve_helpers(self, app_dir):
        """Compile only pure approval/data helpers without importing Streamlit/PyTorch."""
        tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"), filename="app.py")
        wanted = {"load_data", "approve_pending"}
        nodes = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in wanted
        ]
        mod_ast = ast.Module(body=nodes, type_ignores=[])
        ns = {
            "APP_DIR": app_dir,
            "DATA_DIR": app_dir / "data",
            "IMAGE_ROOT": app_dir / "Snake_Images",
            "PENDING_DIR": app_dir / "pending_uploads",
            "WORKBOOK": app_dir / "data" / "Indian_Snake_Identification_Dataset_56_Species.xlsx",
            "PENDING_CSV": app_dir / "data" / "pending_species_submissions.csv",
            "SHEET": "Snake Reference",
            "IMAGE_EXTS": serpent_utils.IMAGE_EXTS,
            "pd": pd,
            "shutil": shutil,
            "norm_name": serpent_utils.norm_name,
            "find_species_folder": serpent_utils.find_species_folder,
            "resolve_safe_subpath": serpent_utils.resolve_safe_subpath,
            "atomic_save_with_backup": serpent_utils.atomic_save_with_backup,
            "atomic_write_csv": serpent_utils.atomic_write_csv,
        }
        exec(compile(mod_ast, "app_subset.py", "exec"), ns)
        return ns

    def _setup_fixture(self, tmp):
        app_dir = Path(tmp)
        data_dir = app_dir / "data"
        pending_dir = app_dir / "pending_uploads" / "sub_1"
        data_dir.mkdir(parents=True)
        pending_dir.mkdir(parents=True)
        img_file = pending_dir / "candidate.jpg"
        Image.new("RGB", (10, 10), color=(0, 128, 0)).save(img_file)

        wb_path = data_dir / "Indian_Snake_Identification_Dataset_56_Species.xlsx"
        book = openpyxl.Workbook()
        ws = book.active
        ws.title = "Snake Reference"
        ws.append([
            "Common name",
            "Scientific name",
            "Venom / medical category",
            "Colour description",
            "Visual / verbal identification clues",
            "Antivenom / treatment coverage note",
            "Dataset group",
            "Broad distribution in India",
            "Caution / taxonomy notes",
        ])
        ws.append(["Indian cobra", "Naja naja", "Venomous", "Brown", "Hood", "", "", "India", ""])
        book.save(wb_path)
        return app_dir, wb_path, data_dir / "pending_species_submissions.csv"

    def test_rejects_empty_name_duplicate_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, wb_path, pending_csv = self._setup_fixture(tmp)
            rows = [
                {
                    "submission_id": "s_empty",
                    "common_name": "Unknown",
                    "scientific_name": "   ",
                    "category": "Unknown",
                    "colour_description": "",
                    "identification_clues": "",
                    "distribution": "",
                    "notes": "",
                    "image_path": "pending_uploads/sub_1/candidate.jpg",
                    "review_status": "Pending expert verification",
                },
                {
                    "submission_id": "s_dup",
                    "common_name": "Cobra",
                    "scientific_name": "  NAJA   naja! ",
                    "category": "Venomous",
                    "colour_description": "",
                    "identification_clues": "",
                    "distribution": "",
                    "notes": "",
                    "image_path": "",
                    "review_status": "Pending expert verification",
                },
                {
                    "submission_id": "s_trav",
                    "common_name": "New snake",
                    "scientific_name": "Boiga testus",
                    "category": "Unknown",
                    "colour_description": "",
                    "identification_clues": "",
                    "distribution": "",
                    "notes": "",
                    "image_path": "../escape.jpg",
                    "review_status": "Pending expert verification",
                },
            ]
            serpent_utils.atomic_write_csv(pending_csv, list(rows[0].keys()), rows)
            ns = self._load_approve_helpers(app_dir)

            ok, msg = ns["approve_pending"]("s_empty")
            self.assertFalse(ok)
            self.assertIn("scientific name", msg.lower())

            ok, msg = ns["approve_pending"]("s_dup")
            self.assertFalse(ok)
            self.assertIn("already exists", msg.lower())

            ok, msg = ns["approve_pending"]("s_trav")
            self.assertFalse(ok)
            self.assertIn("outside", msg.lower())

            # Workbook unchanged after all rejected approvals
            self.assertEqual(openpyxl.load_workbook(wb_path)["Snake Reference"].max_row, 2)

    def test_valid_approval_backs_up_workbook_copies_image_and_updates_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, wb_path, pending_csv = self._setup_fixture(tmp)
            rows = [
                {
                    "submission_id": "s_ok",
                    "common_name": "Test snake",
                    "scientific_name": "Boiga testus",
                    "category": "Non-venomous",
                    "colour_description": "Green",
                    "identification_clues": "Slender",
                    "distribution": "Kerala",
                    "notes": "",
                    "image_path": "pending_uploads/sub_1/candidate.jpg",
                    "review_status": "Pending expert verification",
                }
            ]
            serpent_utils.atomic_write_csv(pending_csv, list(rows[0].keys()), rows)
            ns = self._load_approve_helpers(app_dir)

            ok, _ = ns["approve_pending"]("s_ok")
            self.assertTrue(ok)

            # Workbook updated + backup created
            self.assertEqual(openpyxl.load_workbook(wb_path)["Snake Reference"].max_row, 3)
            backups = list((app_dir / "data" / "backups").glob("*.xlsx"))
            self.assertEqual(len(backups), 1)
            # Image copied into normalized species folder
            copied = app_dir / "Snake_Images" / "boiga_testus" / "candidate.jpg"
            self.assertTrue(copied.is_file())
            # CSV updated
            updated = pd.read_csv(pending_csv, dtype=str).fillna("")
            self.assertEqual(updated.loc[0, "review_status"], "Approved and added to reference dataset")


class TestDownloadModuleIntegration(unittest.TestCase):
    def test_download_module_uses_shared_norm_and_traversal(self):
        import download_species_images as dl

        self.assertEqual(dl.slug("Naja  naja"), "naja_naja")
        self.assertEqual(dl.IMAGE_EXTS, serpent_utils.IMAGE_EXTS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Snake_Images"
            with patch.object(dl, "IMAGE_ROOT", root):
                folder = dl.find_species_folder("Echis carinatus sochureki")
                self.assertEqual(folder, root / "echis_carinatus_sochureki")
                (folder / "nested").mkdir(parents=True)
                (folder / "nested" / "a.jpg").write_bytes(b"img")
                self.assertEqual(len(dl.image_files(folder)), 1)


if __name__ == "__main__":
    unittest.main()
