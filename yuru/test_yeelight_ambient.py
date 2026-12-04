"""Screen lighting policy and normal-LAN handoff tests without real lamps."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent / 'templates/waybar/scripts'))
import yeelight
import yeelight_ambient as ambient


MAC = '00:11:22:33:44:55'
ADDR = ('192.168.0.50', 55443)
OUTPUT = dict(make='LG Electronics', model='Panel', serial='abc')
STATE = dict(power='on', bright='50', ct='3144', rgb='16400000', color_mode='2', hue='23', sat='40', music_on='0')
LIMITS = (8, .36, .5)
PROFILE = dict(interface='wlan0', port=43871, output=OUTPUT, application='starcitizen.exe', lamps={MAC: LIMITS})


class AmbientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.profile = self.home / 'ambient.json'
        self.profile.write_text(json.dumps(PROFILE))
        self.manager = yeelight.Manager(state_path=self.home / 'selection.json')
        self.manager.found(dict(id='lamp', mac=MAC, name='Test lamp', model='stripa', address=ADDR,
                                support={'get_prop', 'set_bright', 'set_power', 'set_rgb', 'set_ct_abx'}, props=STATE),
                           start=False)
        self.device = self.manager.devices['lamp']
        self.device.online = True
        self.controller = self.manager.ambient = ambient.Ambient(self.manager, self.profile)

    def test_panel_option_saved_and_disabled_by_default(self):
        self.assertEqual(self.manager.dispatch({'action': 'status'})['ambient']['phase'], 'off')
        self.manager.dispatch({'action': 'ambient_set', 'enabled': True})
        self.assertTrue(ambient.Ambient(self.manager, self.profile).enabled)
        self.assertEqual(self.controller.enabled_path.stat().st_mode & 0o777, 0o600)
        self.manager.dispatch({'action': 'ambient_set', 'enabled': False})
        self.assertFalse(ambient.Ambient(self.manager, self.profile).enabled)

    def test_focus_checks_output_identity_and_actual_game_app(self):
        profile = self.controller.profile
        display = dict(OUTPUT, name='DP-9', active=True, power=True)
        app = dict(id=23, focused=True, app_id='StarCitizen.exe')
        output = dict(type='output', name='DP-9', nodes=[app])
        tree = dict(nodes=[output])
        self.assertEqual(ambient.eligible(tree, [display], profile), ('DP-9', 23))
        for change in (dict(app_id='rsi launcher.exe'), dict(focused=False)):
            original = dict(app)
            app.update(change)
            self.assertIsNone(ambient.eligible(tree, [display], profile))
            app.update(original)
        self.assertIsNone(ambient.eligible(tree, [dict(display, power=False)], profile))
        self.assertIsNone(ambient.eligible(tree, [dict(display, serial='wrong')], profile))
        output['name'] = 'DP-10'
        self.assertIsNone(ambient.eligible(tree, [display], profile))

    def test_entire_output_does_not_need_a_focused_window(self):
        profile = {k: v for k, v in PROFILE.items() if k != 'application'}
        self.profile.write_text(json.dumps(profile))
        wide = ambient.Profile.read(self.profile)
        display = dict(OUTPUT, name='DP-9', active=True, power=True)
        self.assertEqual(ambient.eligible(None, [display], wide), ('DP-9', None))
        self.assertIsNone(ambient.eligible(None, [dict(display, power=False)], wide))

    def test_manual_adjustment_switches_entire_output_sync_off(self):
        profile = dict(PROFILE, application=None)
        self.profile.write_text(json.dumps(profile))
        controller = self.manager.ambient = ambient.Ambient(self.manager, self.profile)
        self.manager.dispatch({'action': 'ambient_set', 'enabled': True})
        key = ('DP-9', None, None)
        controller.key = key
        lamps = controller.reserve({MAC: ADDR[0]})
        self.assertTrue(controller.keep_running(key, controller.change))
        self.manager.dispatch(dict(action='adjust', delta=5, id='lamp'))
        self.assertFalse(controller.enabled)
        self.assertFalse(controller.keep_running(key, controller.change))
        self.assertFalse(ambient.Ambient(self.manager, self.profile).enabled)
        controller.remember(MAC, STATE)
        with patch.object(lamps[0], 'restore', return_value=STATE):
            controller.release(lamps)
        self.assertEqual(self.device.pending[0][:2], ('set_bright', [55, 'smooth', 80]))

    def test_sparsely_lit_black_image_ignores_hud(self):
        frame = bytearray(bytes(ambient.SIZE[0] * ambient.SIZE[1] * 3))
        for i in range(60, 240):
            frame[(220 * 3 + i * 960):(221 * 3 + i * 960)] = bytes([25, 255, 50])
        self.assertEqual(ambient.scene(bytes(frame))[1], 0)
        rgb, brightness = ambient.scene(bytes([180, 72, 53]) * (ambient.SIZE[0] * ambient.SIZE[1]))
        self.assertGreater(brightness, .2)
        self.assertGreater(rgb[0], rgb[1])
        self.assertGreater(rgb[1], rgb[2])

    def test_dim_cockpit_retains_light_from_a_broad_horizon(self):
        width, height = ambient.SIZE
        dark = bytes([17, 15, 12]) * (width * height)
        soft = bytes([45, 33, 24]) * (width * height)
        horizon = bytearray(dark)
        for row in range(33, 62):
            offset = (row * width + 25) * 3
            horizon[offset:offset + (width - 50)*3] = bytes([92, 62, 37]) * (width - 50)
        self.assertEqual(ambient.scene(dark)[1], 0)
        self.assertGreater(ambient.scene(soft)[1], .12)
        self.assertGreater(ambient.scene(bytes(horizon))[1], ambient.scene(soft)[1])

    def test_hdr_exposure_is_independent_of_capture_reference_white(self):
        # The same 12-nit wall should illuminate the room equally, even if
        # the compositor's white level changes what GSR encodes into H.264.
        size = ambient.SIZE[0]*ambient.SIZE[1]*3
        def meter(white):
            code = round(255 * (12/white)**(1/2.2))
            return ambient.scene(bytes([code])*size, white, 180)[1]
        self.assertAlmostEqual(meter(603), meter(203), delta=.02)
        dark_code = round(255 * (.5/603)**(1/2.2))
        self.assertEqual(ambient.scene(bytes([dark_code])*size, 603, 180)[1], 0)
        self.assertGreater(meter(603), .35)

    def test_video_color_can_change_inside_a_bright_page(self):
        from PIL import Image, ImageDraw

        for white in (None, 603):
            with self.subTest(hdr_white=white):
                for rgb, channel in (((12, 35, 90), 2), ((90, 20, 12), 0)):
                    frame = Image.new('RGB', ambient.SIZE, (248, 248, 248))
                    ImageDraw.Draw(frame).rectangle((45, 25, 207, 109), fill=rgb)
                    color, light = ambient.scene(frame.tobytes(), white)
                    self.assertEqual(color.index(max(color)), channel)
                    self.assertGreater(color[channel] - min(color), .45)
                    self.assertLess(light, .8)
                frame = Image.new('RGB', ambient.SIZE, (248, 248, 248))
                ImageDraw.Draw(frame).rectangle((48, 35, 64, 44), fill=(60, 30, 5))
                color, light = ambient.scene(frame.tobytes(), white)
                self.assertEqual(light, 1)
                self.assertLess(max(color)-min(color), .03)

    def test_music_brightness_precedes_color_and_is_capped(self):
        lamp = ambient.Lamp(self.manager, self.device, LIMITS)
        lamp.music, lamp.send = Mock(), Mock()
        for _ in range(20):
            lamp.render(((1, .5, .2), 1), .1)
        methods = [args.args[1] for args in lamp.send.call_args_list]
        self.assertEqual(methods[0], 'set_bright')
        self.assertIn('set_rgb', methods)
        self.assertEqual(lamp.brightness, LIMITS[0])
        self.assertTrue(all(args.args[2][0] <= LIMITS[0] for args in lamp.send.call_args_list
                            if args.args[1] == 'set_bright'))

    def test_actual_lan_priming_is_verified_after_journaling(self):
        lamp = ambient.Lamp(self.manager, self.device, LIMITS)
        order = Mock()
        with (patch.object(lamp, 'control') as control, patch.object(lamp, 'read', side_effect=[STATE, dict(STATE, bright='1')]),
              patch.object(lamp, 'write', order.write)):
            lamp.prime(order.remember)
        self.assertEqual([call[0] for call in order.mock_calls], ['remember', 'write'])

    def test_manual_queues_until_original_state_is_restored(self):
        c = self.controller
        c.enabled = True
        c.key = ('DP-6', 18)
        lamps = c.reserve({MAC: ADDR[0]})
        self.assertEqual(len(lamps), 1)
        self.assertTrue(self.device.ambient_lease)
        c.remember(MAC, STATE)
        self.manager.dispatch(dict(action='adjust', delta=5, id='lamp'))
        self.assertFalse(c.keep_running(c.key, c.change))
        self.assertFalse(self.device.pending)
        with patch.object(lamps[0], 'restore', return_value=STATE):
            c.release(lamps)
        self.assertFalse(self.device.ambient_lease)
        self.assertEqual(self.device.pending[0][:2], ('set_bright', [55, 'smooth', 80]))
        self.assertFalse(c.journal.exists())

    def test_failed_restore_persists_snapshot_and_does_not_send_manual(self):
        c = self.controller
        lamps = c.reserve({MAC: ADDR[0]})
        c.remember(MAC, STATE)
        self.manager.dispatch(dict(action='adjust', delta=5, id='lamp'))
        with patch.object(lamps[0], 'restore', side_effect=OSError('offline')):
            c.release(lamps)
        self.assertFalse(self.device.pending)
        self.assertNotEqual(c.saved, {})
        self.assertEqual(ambient.Ambient(self.manager, self.profile).saved, {MAC: STATE})

    def test_wrong_neighbor_or_off_lamp_is_not_leased(self):
        c = self.controller
        self.assertFalse(c.reserve({MAC: '192.168.0.5'}))
        self.device.props['power'] = 'off'
        self.assertFalse(c.reserve({MAC: ADDR[0]}))

    def test_invalid_profile_leaves_manual_lan_intact(self):
        self.profile.write_text(json.dumps(dict(PROFILE, port=22)))
        self.manager.ambient = ambient.Ambient(self.manager, self.profile)
        with self.assertRaisesRegex(ValueError, '설정'):
            self.manager.dispatch(dict(action='ambient_set', enabled=True))
        self.assertTrue(self.manager.dispatch(dict(action='adjust', delta=5, id='lamp'))['queued'])


if __name__ == '__main__':
    unittest.main()
