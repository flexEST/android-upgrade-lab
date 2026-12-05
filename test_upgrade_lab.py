from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from examples.make_demo import make
from upgrade_lab import document, inspect

BASE = Path(__file__).parent
CONTRACT = BASE/'examples/contract.json'


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        make(self.root)
        self.before = self.root/'before'
        self.after = self.root/'after'

    def run_inspector(self):
        return inspect(self.before, self.after, document(CONTRACT))

    def sqlite(self, sql):
        with closing(sqlite3.connect(self.after/'app.sqlite')) as con:
            con.executescript(sql)

    def cli(self):
        return subprocess.run([sys.executable, str(BASE/'upgrade_lab.py'), str(self.before), str(self.after),
                               '--contract', str(CONTRACT), '--json'], capture_output=True, text=True)

    def failed(self):
        return {c['check']:c for c in self.run_inspector()['checks'] if not c['passed']}

    def test_healthy_upgrade_cli_and_inputs_unchanged(self):
        files = list(self.before.iterdir()) + list(self.after.iterdir())
        digests = [hashlib.sha256(p.read_bytes()).digest() for p in files]
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['passed'])
        self.assertNotIn('synthetic note', result.stdout)
        self.assertEqual(digests, [hashlib.sha256(p.read_bytes()).digest() for p in files])

    def test_right_schema_but_broken_data(self):
        self.sqlite("DELETE FROM notes WHERE id = 102; UPDATE notes SET content='corrupted' WHERE id=101;")
        result = self.cli()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(set(self.failed()), {'notes retained row identities','notes preserved values'})
        self.assertNotIn('corrupted', result.stdout)

    def test_wrong_backfill(self):
        self.sqlite('UPDATE notes SET archived = 1 WHERE id = 101;')
        self.assertEqual(self.failed()['notes migration backfill']['wrong_rows'], 1)

    def test_migration_without_schema_bump(self):
        self.sqlite('PRAGMA user_version = 1;')
        self.assertIn('after schema version', self.failed())

    def test_version_code_rollback(self):
        (self.after/'app.json').write_text('{"versionCode":99,"package":"example.upgradedemo"}')
        self.assertIn('version advanced', self.failed())

    def test_missing_column_detected_not_sqlite_quote_fallback(self):
        self.sqlite('ALTER TABLE notes RENAME COLUMN content TO text;')
        self.assertEqual(self.failed()['notes required columns']['missing_after'], ['content'])

    def test_preference_type_and_value_preserved(self):
        path = self.after/'prefs.xml'
        path.write_text(path.read_text().replace('<boolean name="dark_mode" value="true"/>',
                                                '<string name="dark_mode">true</string>'))
        self.assertIn('preference use_dark_mode -> dark_mode', self.failed())

    def test_unexpected_new_row_and_contract_exception(self):
        self.sqlite("INSERT INTO notes VALUES (103,'new',0,0);")
        self.assertIn('notes retained row identities', self.failed())
        contract = document(CONTRACT)
        contract['tables']['notes']['allow_new_rows'] = True
        self.assertTrue(inspect(self.before, self.after, contract)['passed'])

    def test_reject_active_sqlite_sidecar(self):
        (self.after/'app.sqlite-wal').touch()
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn('checkpointed standalone copy', result.stderr)

    def test_reject_package_mismatch(self):
        (self.after/'app.json').write_text('{"versionCode":101,"package":"example.other"}')
        self.assertEqual(self.cli().returncode, 1)

    def test_composite_primary_keys(self):
        for root, schema in [(self.before,1),(self.after,2)]:
            with closing(sqlite3.connect(root/'app.sqlite')) as con:
                con.executescript(f"CREATE TABLE pairs(a INTEGER,b TEXT,value INTEGER, PRIMARY KEY(a,b));"
                                  f"INSERT INTO pairs VALUES (7,'b',91), (7,'c',38); PRAGMA user_version = {schema};")
        contract = {'schema_before':1,'schema_after':2,
                    'tables':{'pairs':{'keys':['a','b'],'preserve':{'value':'value'}}}}
        self.assertTrue(inspect(self.before,self.after,contract)['passed'])

    def test_no_declared_pk_fails_even_for_unique_fixture_rows(self):
        self.sqlite('CREATE TABLE replacement AS SELECT * FROM notes; DROP TABLE notes; ALTER TABLE replacement RENAME TO notes;')
        self.assertIn('notes declared primary key', self.failed())

    def test_invalid_shared_prefs_xml_errors(self):
        (self.after/'prefs.xml').write_text('<!DOCTYPE map><map />')
        self.assertEqual(self.cli().returncode, 1)


if __name__ == '__main__':
    unittest.main()
