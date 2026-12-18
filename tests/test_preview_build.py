"""The renderer's build check never calls the publisher or uses account credentials."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from deploy import preview_build as b


class BuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bundle = self.dir / 'demo'
        self.bundle.mkdir()
        (self.bundle / 'episode.py').write_text('print(42)\n')
        self.row = dict(id='demo', approved=True, seconds=48, digest=b.fingerprint(self.bundle))
        self.manifest([self.row])

    def manifest(self, items):
        (self.dir / 'queue.json').write_text(json.dumps(items))

    def test_empty_or_unapproved(self):
        for rows in ([], [dict(self.row, approved=False)], [dict(self.row, approved=1)]):
            self.manifest(rows)
            self.assertIsNone(b.choose(self.dir, set()))

    def test_idempotent(self):
        self.assertEqual(b.choose(self.dir, set()), self.row)
        self.assertIsNone(b.choose(self.dir, {self.row['digest']}))

    def test_source_change_needs_new_digest(self):
        (self.bundle / 'episode.py').write_text('print(43)\n')
        with self.assertRaises(ValueError):
            b.choose(self.dir, set())

    def test_dont_accept_external_paths(self):
        self.manifest([dict(self.row, id='../other')])
        with self.assertRaises(ValueError):
            b.choose(self.dir, set())
        (self.bundle / 'other.py').symlink_to(self.dir / 'queue.json')
        with self.assertRaises(ValueError):
            b.fingerprint(self.bundle)

    def test_no_credentials_in_job(self):
        with patch.dict(os.environ, {'TEST_KEY': 'example'}):
            env = b.environment(self.dir)
        self.assertNotIn('TEST_KEY', env)
        self.assertEqual(env['HOME'], str(self.dir))

    def test_invalid_output_stops(self):
        path = self.dir / 'preview.mp4'
        path.touch()
        with self.assertRaises(ValueError):
            b.validate(path, 48)
        path.unlink()
        path.symlink_to(self.bundle / 'episode.py')
        with self.assertRaises(ValueError):
            b.validate(path, 48)

    def test_write_gate(self):
        for event, ref, dry, allowed in [
                ('push', 'refs/heads/main', 'false', False),
                ('schedule', 'refs/heads/main', 'false', True),
                ('workflow_dispatch', 'refs/heads/main', 'true', False),
                ('workflow_dispatch', 'refs/heads/main', 'false', True),
                ('workflow_dispatch', 'refs/heads/test', 'false', False),
                ('workflow_dispatch', 'refs/heads/main', '', False)]:
            self.assertEqual(b.can_save(event, ref, dry), allowed)
