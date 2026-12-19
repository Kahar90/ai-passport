import unittest

from PIL import Image

from bridge.stage import FOREVER, Element, Plate, Scene, picture_element

CARD = Plate("card", (100, 100, 300, 200), 20)
RED = Image.new("RGBA", (20, 10), (255, 0, 0, 255))
BLUE = Image.new("RGBA", (20, 10), (0, 0, 255, 255))


def red(x=150, y=120, **extra):
    return picture_element("text", RED, x, y, **extra)


def pixel(scene, now, x, y):
    image, left, top = scene.frame(now)
    if not (0 <= x - left < image.width and 0 <= y - top < image.height):
        return (0, 0, 0, 0)
    return image.getpixel((x - left, y - top))


class SceneTests(unittest.TestCase):
    def test_first_picture_is_complete_at_once(self):
        scene = Scene()
        scene.set([CARD], [red()], 0.0)
        self.assertEqual(pixel(scene, 0.0, 155, 125), (255, 0, 0, 255))
        self.assertEqual(scene.fps(0.0), 0)

    def test_kept_key_moves_through_the_middle(self):
        scene = Scene()
        scene.set([CARD], [red(y=120)], 0.0)
        scene.set([CARD], [red(y=180)], 1.0)
        tops = [scene.place("text", 1.0 + step / 60)[1] for step in range(60)]
        self.assertEqual(tops, sorted(tops))
        self.assertEqual((tops[0], tops[-1]), (120, 180))
        self.assertLess(max(b - a for a, b in zip(tops, tops[1:])), 10)

    def test_new_key_fades_in_and_missing_key_fades_out(self):
        scene = Scene()
        scene.set([CARD], [red()], 0.0)
        scene.set([CARD], [picture_element("other", BLUE, 250, 150)], 1.0)
        self.assertGreater(pixel(scene, 1.02, 155, 125)[0], 100)
        self.assertLess(pixel(scene, 1.02, 255, 155)[2], 120)
        self.assertEqual(pixel(scene, 3.0, 255, 155), (0, 0, 255, 255))
        self.assertIsNone(scene.place("text", 3.0))

    def test_hidden_element_survives_rest(self):
        scene = Scene()
        scene.set([CARD], [red(alpha=0.0)], 0.0)
        scene.frame(0.0)
        scene.set([CARD], [red(alpha=1.0)], 1.0)
        self.assertIsNotNone(scene.place("text", 1.0))
        self.assertEqual(pixel(scene, 3.0, 155, 125)[:3], (255, 0, 0))

    def test_key_that_returns_while_leaving_stays(self):
        scene = Scene()
        scene.set([CARD], [red()], 0.0)
        scene.set([CARD], [], 1.0)
        scene.set([CARD], [red()], 1.05)
        self.assertEqual(pixel(scene, 3.0, 155, 125), (255, 0, 0, 255))

    def test_growing_card_never_shows_content_outside_itself(self):
        scene = Scene()
        small = Plate("card", (100, 180, 300, 200), 8)
        scene.set([small], [], 0.0)
        scene.set([CARD], [red(y=110, clip="card")], 1.0)
        for step in range(30):
            now = 1.0 + step / 60
            image, left, top = scene.frame(now)
            edge = scene._plates["card"].rect(now)[1]
            if edge <= top:
                continue
            above = image.crop((0, 0, image.width, edge - top))
            self.assertEqual(above.getextrema()[3][1], 0, now)

    def test_new_line_stays_below_the_line_that_moves_up(self):
        def lines(top, count):
            return [picture_element(("line", i), RED, 150, top + 10 + 25 * i, clip="card") for i in range(count)]

        scene = Scene()
        scene.set([Plate("card", (100, 155, 300, 200), 8)], lines(155, 1), 0.0)
        scene.set([Plate("card", (100, 130, 300, 200), 8)], lines(130, 2), 1.0)
        for step in range(40):
            now = 1.0 + step / 60
            gap = scene.place(("line", 1), now)[1] - scene.place(("line", 0), now)[1]
            self.assertAlmostEqual(gap, 25, delta=1)

    def test_a_kept_label_stays_above_a_new_button(self):
        label = picture_element("label", RED, 150, 120, clip="card")
        scene = Scene()
        scene.set([CARD], [picture_element("wide", BLUE, 150, 120, clip="card"), label], 0.0)
        scene.set([CARD], [picture_element("narrow", BLUE, 150, 120, clip="card"), label], 1.0)
        for now in (1.02, 1.1, 3.0):
            self.assertEqual(pixel(scene, now, 155, 125)[:3], (255, 0, 0))

    def test_new_text_travels_with_its_neighbour(self):
        scene = Scene()
        scene.set([CARD], [red(y=110, clip="card")], 0.0)
        new = picture_element("new", BLUE, 150, 170, clip="card")
        scene.set([CARD], [red(y=150, clip="card"), new], 1.0)
        for step in range(30):
            now = 1.0 + step / 60
            gap = scene.place("new", now)[1] - scene.place("text", now)[1]
            self.assertLessEqual(abs(gap - 20), 1)

    def test_content_waits_until_a_growing_card_has_room(self):
        scene = Scene()
        small, big = Plate("card", (190, 180, 210, 200), 5), Plate("card", (100, 0, 400, 200), 20)
        scene.set([small], [], 0.0)
        scene.set([big], [red(y=20, clip="card")], 1.0)
        self.assertEqual(scene._sprites["text"].alpha.at(1.1), 0.0)
        self.assertEqual(pixel(scene, 3.0, 155, 25), (255, 0, 0, 255))

    def test_window_holds_still_while_the_card_resizes(self):
        scene = Scene()
        scene.set([Plate("card", (100, 180, 300, 200), 8)], [], 0.0)
        scene.frame(0.0)
        scene.set([CARD], [], 1.0)
        places = {(left, top, image.size) for image, left, top in
                  (scene.frame(1.0 + step / 60) for step in range(12))}
        self.assertEqual(len(places), 1)

    def test_start_position_hands_over_from_another_window(self):
        scene = Scene()
        scene.set([CARD], [red()], 0.0, starts={"text": (40, 60, 60, 70)})
        self.assertEqual(scene.place("text", 0.0)[:2], (40, 60))
        self.assertEqual(pixel(scene, 0.0, 45, 65), (255, 0, 0, 255))
        self.assertEqual(scene.place("text", 2.0)[:2], (150, 120))

    def test_still_scene_never_animates(self):
        scene = Scene(still=True)
        scene.set([CARD], [red()], 0.0)
        scene.set([CARD], [red(y=180)], 1.0)
        self.assertEqual(scene.place("text", 1.0)[1], 180)
        self.assertEqual(scene.fps(1.0), 0)

    def test_live_picture_gets_its_age_and_keeps_the_clock_running(self):
        ages = []

        def draw(age):
            ages.append(round(age, 2))
            return RED

        scene = Scene()
        scene.set([CARD], [Element("wave", draw, 150, 120, 20, 10, life=FOREVER)], 5.0)
        scene.frame(5.0)
        scene.frame(5.5)
        self.assertEqual(ages, [0.0, 0.5])
        self.assertEqual(scene.fps(5.5), 30)

    def test_short_lived_picture_rests_on_its_last_frame(self):
        def draw(age):
            return BLUE if age >= 0.3 else RED

        scene = Scene()
        scene.set([CARD], [Element("mark", draw, 150, 120, 20, 10, life=0.3)], 0.0)
        self.assertEqual(pixel(scene, 0.1, 155, 125), (255, 0, 0, 255))
        self.assertEqual(scene.fps(0.1), 60)
        self.assertEqual(pixel(scene, 0.4, 155, 125), (0, 0, 255, 255))
        self.assertEqual(scene.fps(0.4), 0)
        self.assertEqual(pixel(scene, 0.5, 155, 125), (0, 0, 255, 255))
