import unittest
import numpy as np
import mlbb_counter as c


class Banners(unittest.TestCase):
    def test_dark_enemy_ribbon_on_blue_scene(self):
        im = np.full((116,400,3), (110,210,160), np.uint8)
        im[58:,120:280] = (5,20,30)
        im[68:72,120:280] = (177,198,150)
        im[108:111,120:280] = (4,200,180)
        self.assertEqual(c.banner_side(im),"red")

    def test_blue_with_red_effects(self):
        im = np.full((116,400,3), (1,215,160), np.uint8)
        im[58:,120:280] = (0,0,45)
        im[69:109,120:280] = (125,164,185)
        self.assertEqual(c.banner_side(im),"blue")
        self.assertEqual(c.banner_side(im*0),"unknown")

    def check(self, colours, missing=(), ally=False, cut=False):
        seq = []
        for i in range(22):
            k = 20 if ally else 17 + (i>=6) + (i>=11) + (i>=16)
            seq.append((i/2, {"live":None if i in missing else (k,5,2)}, cut and i==12))
        return c.decision(seq,8,3,[[8,3]],colours).state

    def test_dropped_frames(self):
        self.assertEqual(self.check(["blue","blue"],(7,8,9)),"ready")
        self.assertEqual(self.check(["unknown","blue"],(7,8,9)),"review")
        self.assertEqual(self.check(["blue","blue"],(7,8,9,10)),"review")

    def test_exclusions(self):
        self.assertEqual(self.check(["blue","blue"],ally=True),"reject")
        self.assertEqual(self.check(["red","unknown"]),"reject")
        self.assertEqual(self.check(["blue","blue"],cut=True),"review")
        self.assertEqual(self.check(["blue","blue"],range(6,11)),"review")

    def test_scanner_uses_ribbon_before_ocr(self):
        import mlbb_mode as mode
        from unittest.mock import patch
        blue = np.full((116,400,3), (0,0,180), np.uint8)
        blue[58:,120:280] = (32,32,32)
        blue[70:106,120:280] = (200,50,80)
        red = blue[:,:,::-1].copy()
        for frame in (red,blue):
            frame[86:90,178:222] = 240
        with patch.object(mode.subprocess, "check_output", return_value=red.tobytes()+blue.tobytes()), patch.object(mode,"ocr",side_effect=lambda rows:[(t,3) for t,_ in rows]):
            self.assertEqual(mode._scan_banners("clip",0,1,lambda:None),[(.75,3)])
