"""Synthetic lock checks: no application DB, network or real consumers."""
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from bot_lock import exclusive_state


def probe(path, role, output):
    try:
        with exclusive_state(path, role=role):
            output.put(True)
    except RuntimeError:
        output.put(False)


@unittest.skipUnless(os.name == 'posix', 'Production split uses POSIX flock')
class RoleLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'reviews.sqlite3')

    def available(self, role):
        context = multiprocessing.get_context('spawn')
        output = context.Queue()
        process = context.Process(target=probe, args=(self.path, role, output))
        process.start()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail('Lock probe hung')
        self.assertEqual(process.exitcode, 0)
        result = output.get(timeout=2)
        output.close()
        output.join_thread()
        return result

    def test_legacy_blocks_every_role(self):
        with exclusive_state(self.path):
            for role in ('legacy', 'core', 'telegram'):
                self.assertFalse(self.available(role))

    def test_core_and_telegram_coexist_without_duplicates(self):
        with exclusive_state(self.path, role='core'):
            self.assertTrue(self.available('telegram'))
            self.assertFalse(self.available('core'))
            self.assertFalse(self.available('legacy'))

    def test_telegram_blocks_duplicate_and_legacy(self):
        with exclusive_state(self.path, role='telegram'):
            self.assertFalse(self.available('telegram'))
            self.assertFalse(self.available('legacy'))
            self.assertTrue(self.available('core'))

    def test_failed_duplicate_releases_shared_descriptor(self):
        with exclusive_state(self.path, role='core'):
            with self.assertRaises(RuntimeError):
                with exclusive_state(self.path, role='core'):
                    pass
        self.assertTrue(self.available('legacy'))

    def test_release_after_exception(self):
        with self.assertRaises(ValueError):
            with exclusive_state(self.path, role='telegram'):
                raise ValueError('test')
        self.assertTrue(self.available('legacy'))

    def test_unknown_role_rejected_before_files(self):
        with self.assertRaises(ValueError):
            with exclusive_state(self.path, role='typo'):
                pass
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_symlink_refused(self):
        target = Path(self.tmp.name) / 'untouched'
        target.write_text('safe')
        (Path(self.tmp.name) / 'bot-instance.lock').symlink_to(target)
        with self.assertRaises(RuntimeError):
            with exclusive_state(self.path):
                pass
        self.assertEqual(target.read_text(), 'safe')


if __name__ == '__main__':
    unittest.main()
