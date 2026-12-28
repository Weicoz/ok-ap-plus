"""家园各处星标共用的缩放、偏移与不完整行回归。"""

import unittest
from pathlib import Path

import cv2
import numpy as np

from src.image.home_items import item_grade, reference_frame
from src.image.home_recipes import ingredient_grade, product_grade
from tests.test_home_fixtures import FIXTURES, fixture_frame

ROOT = Path(__file__).resolve().parents[1]


class HomeItemGradeTests(unittest.TestCase):
    def test_shifted_recipe_reads_every_grade_at_native_resolution(self):
        for grades, product in (("5345", 4), ("2453", 3), ("5111", 1)):
            frame = fixture_frame(f"stew{grades}.png", 1250, 350)
            for dx, dy in ((-6, 6), (6, -6)):
                shifted = np.roll(frame, (dy, dx), axis=(0, 1))
                for height in (720, 900, 1080, 1440, 2160):
                    with self.subTest(grades=grades, height=height, dx=dx, dy=dy):
                        image = cv2.resize(shifted, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
                        self.assertEqual(product_grade(image), product)
                        self.assertEqual([ingredient_grade(image, i) for i in range(4)], list(map(int, grades)))

    def test_local_scale_and_position_are_independent_of_frame_scale(self):
        # 星标尺寸与整体分辨率分别变化。保留实图的图标、数量条和出售箱的倾斜。
        for path, x, y, pitch, grade in (
            (FIXTURES / "food_grade_3.png", 76, 26, 19.4, 3),
            (FIXTURES / "stew5345.png", 48, 30, 9.3, 5),
            (FIXTURES / "inventory.jpg", 742, 432, 8.5, 5),
            (FIXTURES / "ingredients.jpg", 742, 166, 8.5, 0),
            (FIXTURES.parent / "home_farm_hut/slots.webp", 243, 113, 11.8, 5),
            (ROOT / "ok_templates/home_seed_storage.png", 1138, 996, 10.8, 4),
            (FIXTURES / "sale_cards.webp", 231, 164, 12.6, 1),
            (FIXTURES / "sale_full.webp", 398, 256, 7.5, 4),
            (FIXTURES / "sale_full.webp", 388, 492, 7.5, 0),
        ):
            source = cv2.imread(str(path))
            assert source is not None, path
            for scale, dx, dy in ((0.8, 6, -6), (1.2, -6, 6), (0.9, 3.5, 3.5)):
                transform = cv2.getRotationMatrix2D((x - 0.5, y - 0.5), 0, scale)
                transform[:, 2] += np.array([96 - x + dx, 48 - y + dy])
                patch = cv2.warpAffine(source, transform, (192, 96))
                frame = np.zeros((1080, 1920, 3), np.uint8)
                frame[492:588, 864:1056] = patch
                for size in ((1280, 720), (1920, 1080), (2560, 1440)):
                    with self.subTest(name=path.name, grade=grade, scale=scale, size=size):
                        image = reference_frame(cv2.resize(frame, size, interpolation=cv2.INTER_AREA))
                        self.assertEqual(item_grade(image, 960, 540, pitch), grade)

    def test_occluded_small_stars_never_downgrade_the_item(self):
        frame = fixture_frame("stew5345.png", 1250, 350)
        for x in (1279, 1298, 1317):
            for fill in (0, 255):
                with self.subTest(x=x, fill=fill):
                    partial = frame.copy()
                    partial[370:390, x - 4 : x + 5] = fill
                    self.assertEqual(ingredient_grade(partial, 0), 0)

    def test_tilted_five_star_row_keeps_both_ends(self):
        frame = fixture_frame("food_grade_5.png", 1492, 348)
        for angle in (-2.7, 2.7):
            with self.subTest(angle=angle):
                transform = cv2.getRotationMatrix2D((1567.5, 373.5), angle, 1.2)
                tilted = cv2.warpAffine(frame, transform, (1920, 1080))
                self.assertEqual(product_grade(tilted), 5)

    def test_compressed_star_cores_and_gaps_beside_artwork(self):
        ingredients = fixture_frame("granary5554.png", 1250, 350)
        seeds = cv2.imread(str(ROOT / "ok_templates/home_seed_storage.png"))
        assert seeds is not None
        for frame, x, y, pitch, grade in ((ingredients, 1298, 380, 9.3, 5), (seeds, 1294, 996, 10.8, 1)):
            with self.subTest(grade=grade):
                area = frame[y - 48 : y + 48, x - 96 : x + 96]
                small = cv2.resize(area, (128, 64), interpolation=cv2.INTER_AREA)
                ok, encoded = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 65])
                self.assertTrue(ok)
                decoded = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
                assert decoded is not None
                area[:] = cv2.resize(decoded, (192, 96), interpolation=cv2.INTER_AREA)
                self.assertEqual(item_grade(frame, x, y, pitch), grade)

    def test_outline_width_and_bright_spots_alone_are_not_stars(self):
        frame = np.full((1080, 1920, 4), 230, np.uint8)
        frame[534:546, 930:990, :3] = (130, 110, 87)
        self.assertEqual(item_grade(frame, 960, 540, 12), 0)
        for x in range(936, 985, 12):
            frame[536:544, x - 3 : x + 3, :3] = 255
        self.assertEqual(item_grade(frame, 960, 540, 12), 0)
