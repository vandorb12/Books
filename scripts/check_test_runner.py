"""Isolated regression checks for INFRA-001. Run with the Books venv."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import test_books

SETTINGS = """
import os
SECRET_KEY = 'synthetic'
INSTALLED_APPS = []
DATABASES = {'default': {
    'ENGINE': 'django.db.backends.sqlite3',
    'NAME': os.path.join(os.environ['DJANGO_DATA_DIR'], 'db.sqlite3'),
    'TEST': {'NAME': os.environ['DJANGO_TEST_DB']},
}}
"""

CASES = """
import os
from pathlib import Path
from django.db import connection
from django.test import TestCase

def record(name):
    path = Path(connection.settings_dict['NAME'])
    assert path.is_file()
    assert path.parent == Path(os.environ['DJANGO_DATA_DIR']).parent
    Path(name).write_text(str(path))

class First(TestCase):
    def test_a(self):
        record('one')

    def test_b(self):
        record('two')

class Second(TestCase):
    def test_c(self):
        record('three')
"""


class RunnerChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for folder in ('config', 'core', 'scripts'):
            (self.root / folder).mkdir()
            (self.root / folder / '__init__.py').touch()
        (self.root / 'config/settings.py').write_text(SETTINGS)
        (self.root / 'core/tests.py').write_text(CASES)
        shutil.copy(test_books.__file__, self.root / 'scripts')
        shutil.copy(test_books.ROOT / 'manage.py', self.root)
        self.cache = self.root / '.pytest_cache/books/seconds.json'

    def invoke(self, *args, success=True):
        env = dict(os.environ, DJANGO_DATA_DIR=str(self.root / 'forbidden'),
                   DJANGO_TEST_DB=str(self.root / 'forbidden.sqlite3'))
        proc = subprocess.run([sys.executable, *args], cwd=self.root, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode == 0, success, proc.stdout)
        return proc.stdout

    def test_routes_and_isolates(self):
        output = self.invoke('scripts/test_books.py', '-j', '2')
        self.assertIn('PASS 3/3', output)
        one, two, three = [(self.root / name).read_text() for name in ('one', 'two', 'three')]
        self.assertEqual(one, two)
        self.assertNotEqual(one, three)
        for path in (one, three):
            self.assertFalse(Path(path).exists())
        self.assertFalse((self.root / 'forbidden.sqlite3').exists())
        self.assertEqual(len(json.loads(self.cache.read_text())), 3)
        output = self.invoke('manage.py', 'test', '--noinput', 'core.tests.First.test_b')
        self.assertIn('1 cached timings', output)
        self.assertIn('PASS 1/1', output)
        self.assertEqual(len(json.loads(self.cache.read_text())), 3)
        self.assertIn('--failfast', self.invoke('manage.py', 'test', '--help'))

    def test_failures(self):
        cases = self.root / 'core/tests.py'
        cases.write_text('')
        self.assertIn('Empty', self.invoke('scripts/test_books.py', success=False))
        self.assertIn('missing', self.invoke('scripts/test_books.py', 'core.missing', success=False))
        cases.write_text(CASES.replace("record('one')", "self.fail('sentinel')"))
        self.assertIn('sentinel', self.invoke('manage.py', 'test', 'core', success=False))
        cases.write_text(CASES.replace("record('one')", "os._exit(7)"))
        self.assertIn('FAIL 0/3', self.invoke('scripts/test_books.py', '-j', '1', success=False))
        self.assertFalse(self.cache.exists())

    def test_busy_checkout(self):
        self.cache.parent.mkdir(parents=True)
        with (self.cache.parent / 'run.lock').open('a+b') as lock:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn('active', self.invoke('manage.py', 'test', success=False))

    def test_balance_and_corrupt_history(self):
        ids = ['a.x', 'a.y', 'b.x', 'c.x']
        self.assertEqual(test_books.assign(ids, {'c.x': 50}, 2), [['c.x'], ids[:3]])
        path = self.root / 'history'
        path.write_text('broken')
        self.assertEqual(test_books.history_from(path), {})
        path.write_text('{"a": -1, "b": "x", "c": 0.5}')
        self.assertEqual(test_books.history_from(path), {'c': 0.5})


if __name__ == '__main__':
    unittest.main()
