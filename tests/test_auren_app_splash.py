"""Unit and parity tests for Minerva monochrome startup splash and non-destructive boot."""

import base64
import io
import json
import re
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import auren_app  # noqa: E402
import lunvri_desktop  # noqa: E402


def _extract_webp_data_uri(html: str) -> str:
    match = re.search(r'data:image/webp;base64,[A-Za-z0-9+/=]+', html)
    assert match is not None, 'Expected inline data:image/webp;base64 URI'
    return match.group(0)


class MinervaSplashTests(unittest.TestCase):
    def test_splash_html_embeds_strict_monochrome_webp_under_25kb(self):
        html = auren_app.splash_html(started_ms=1700000000000)
        self.assertLess(len(html.encode('utf-8')), 25_000)

        uri = _extract_webp_data_uri(html)
        raw = base64.b64decode(uri.split(',', 1)[1])
        img = Image.open(io.BytesIO(raw)).convert('RGBA')
        self.assertEqual(img.size, (208, 208))

        pixels = img.get_flattened_data() if hasattr(img, 'get_flattened_data') else img.getdata()
        non_mono = [(r, g, b, a) for r, g, b, a in pixels if a > 0 and not (r == g == b)]
        self.assertEqual(non_mono, [], f'Found colored pixels: {non_mono[:5]}')

    def test_splash_html_uses_exact_tokens_and_no_legacy_pulse(self):
        html = auren_app.splash_html(started_ms=123456)
        for token in (
            '#080d17',
            '104px',
            'auren-loading',
            '2.6s ease-in-out infinite',
            '0.58',
            '0.92',
            '0.985',
            '1.015',
            '--auren-pulse-delay',
            'prefers-reduced-motion: reduce',
        ):
            self.assertIn(token, html)
        self.assertNotIn('112px', html)
        self.assertNotIn('aurenPulse', html)
        self.assertNotIn('filter: grayscale(1) brightness(0.74)', html)

    def test_splash_html_fallback_applies_monochrome_filter_when_webp_missing(self):
        orig_exists = Path.exists

        def fake_exists(self_path: Path) -> bool:
            if self_path.name == 'minerva-splash-mono.webp':
                return False
            return orig_exists(self_path)

        with patch.object(Path, 'exists', fake_exists):
            html = auren_app.splash_html()
        self.assertIn('data:image/png;base64,', html)
        self.assertIn('filter: grayscale(1) brightness(0.74)', html)

    def test_lunvri_desktop_startup_html_uses_monochrome_webp(self):
        html = lunvri_desktop.startup_html()
        self.assertIn('data:image/webp;base64,', html)
        self.assertIn('auren-loading', html)
        self.assertEqual(_extract_webp_data_uri(html), _extract_webp_data_uri(auren_app.splash_html()))

    def test_app_html_and_build_match_splash_and_inline_head_style(self):
        splash_uri = _extract_webp_data_uri(auren_app.splash_html())
        app_html = (ROOT / 'src/app.html').read_text(encoding='utf-8')
        self.assertEqual(_extract_webp_data_uri(app_html), splash_uri)
        head_end = app_html.index('</head>')
        splash_style_pos = app_html.index('#splash-screen {')
        self.assertLess(splash_style_pos, head_end, '#splash-screen style must be inside <head>')
        self.assertNotIn('filter: grayscale(1) brightness(0.74)', app_html)

        build_index = ROOT / 'build/index.html'
        if build_index.exists():
            built_html = build_index.read_text(encoding='utf-8')
            self.assertEqual(_extract_webp_data_uri(built_html), splash_uri)
            self.assertLess(built_html.index('#splash-screen {'), built_html.index('</head>'))


class BackendProbeAndBootTests(unittest.TestCase):
    def test_probe_backend_classifies_ready_wrong_auth_and_down(self):
        class FakeResp:
            def __init__(self, status: int, payload: dict):
                self.status = status
                self._raw = json.dumps(payload).encode('utf-8')

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(
            auren_app._NO_PROXY_OPENER,
            'open',
            return_value=FakeResp(200, {'features': {'auth': False}}),
        ):
            self.assertEqual(auren_app.probe_backend(), 'ready')
            self.assertTrue(auren_app.healthy())

        with patch.object(
            auren_app._NO_PROXY_OPENER,
            'open',
            return_value=FakeResp(200, {'features': {'auth': True}}),
        ):
            self.assertEqual(auren_app.probe_backend(), 'wrong_auth')
            self.assertFalse(auren_app.healthy())

        with patch.object(
            auren_app._NO_PROXY_OPENER,
            'open',
            side_effect=OSError('connection refused'),
        ):
            self.assertEqual(auren_app.probe_backend(), 'down')
            self.assertFalse(auren_app.healthy())

    def test_waits_for_activating_systemd_without_killing_or_spawning(self):
        probes = iter(['down', 'down', 'ready'])
        state = {}
        with (
            patch.object(auren_app, 'PORT', 8080),
            patch.object(auren_app, 'probe_backend', side_effect=lambda timeout=0.35: next(probes, 'ready')),
            patch.object(auren_app, 'systemd_unit_state', return_value='activating'),
            patch.object(auren_app, 'uvicorn_running', return_value=True),
            patch.object(auren_app, 'spawn_server') as spawn_mock,
            patch.object(auren_app.subprocess, 'run') as run_mock,
            patch.object(threading.Event, 'wait', return_value=False),
        ):
            ok = auren_app.ensure_backend_running(threading.Event(), state, wait_timeout=5.0)
        self.assertTrue(ok)
        self.assertTrue(state['ready'])
        spawn_mock.assert_not_called()
        run_mock.assert_not_called()

    def test_starts_inactive_systemd_unit_on_port_8080_without_spawn(self):
        probes = iter(['down', 'down', 'ready'])
        unit_states = iter(['inactive', 'activating', 'active'])
        state = {}
        with (
            patch.object(auren_app, 'PORT', 8080),
            patch.object(auren_app, 'probe_backend', side_effect=lambda timeout=0.35: next(probes, 'ready')),
            patch.object(auren_app, 'systemd_unit_state', side_effect=lambda unit=auren_app.SYSTEMD_UNIT: next(unit_states, 'active')),
            patch.object(auren_app, 'uvicorn_running', return_value=False),
            patch.object(auren_app, 'spawn_server') as spawn_mock,
            patch.object(auren_app.subprocess, 'run') as run_mock,
            patch.object(threading.Event, 'wait', return_value=False),
        ):
            ok = auren_app.ensure_backend_running(threading.Event(), state, wait_timeout=5.0)
        self.assertTrue(ok)
        self.assertTrue(state['ready'])
        spawn_mock.assert_not_called()
        run_mock.assert_called_once_with(
            ['systemctl', '--user', 'start', '--no-block', auren_app.SYSTEMD_UNIT],
            check=False,
            timeout=3.0,
        )

    def test_falls_back_to_spawn_server_when_systemd_unavailable_or_failed(self):
        for unit_state in (None, 'failed'):
            fake_proc = MagicMock()
            fake_proc.poll.return_value = None
            probes = iter(['down', 'ready'])
            state = {}
            with (
                patch.object(auren_app, 'PORT', 8080),
                patch.object(auren_app, 'probe_backend', side_effect=lambda timeout=0.35: next(probes, 'ready')),
                patch.object(auren_app, 'systemd_unit_state', return_value=unit_state),
                patch.object(auren_app, 'uvicorn_running', return_value=False),
                patch.object(auren_app, 'spawn_server', return_value=fake_proc) as spawn_mock,
                patch.object(threading.Event, 'wait', return_value=False),
            ):
                ok = auren_app.ensure_backend_running(threading.Event(), state, wait_timeout=5.0)
            self.assertTrue(ok)
            self.assertTrue(state['ready'])
            spawn_mock.assert_called_once_with(kill_existing=False)


if __name__ == '__main__':
    unittest.main()
