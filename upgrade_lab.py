#!/usr/bin/env python3
"""Check preserved app state in before/after Android upgrade evidence snapshots."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import xml.etree.ElementTree as ET

MAX_ROWS = 50_000
MAX_TEXT_BYTES = 1024 * 1024


def bounded_read(path):
    with path.open('rb') as f:
        contents = f.read(MAX_TEXT_BYTES + 1)
    if len(contents) > MAX_TEXT_BYTES:
        raise ValueError(f'{path.name} exceeds the 1 MiB input limit')
    return contents


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key!r}')
        result[key] = value
    return result


def document(path):
    def invalid_constant(token):
        raise ValueError(f'invalid JSON constant: {token}')
    return json.loads(bounded_read(path), object_pairs_hook=unique_object, parse_constant=invalid_constant)


def prefs(path):
    data = bounded_read(path).decode('utf-8-sig')
    if '<!DOCTYPE' in data.upper() or '<!ENTITY' in data.upper():
        raise ValueError('preference XML cannot contain DTD or entity declarations')
    root = ET.fromstring(data)
    if root.tag != 'map':
        raise ValueError('preference XML must have an Android SharedPreferences <map> root')
    values = {}
    for node in root:
        key = node.get('name')
        if not key or key in values:
            raise ValueError('missing or duplicate preference name')
        if node.tag == 'string' and not len(node):
            value = node.text or ''
        elif node.tag == 'set' and all(c.tag == 'string' and not len(c) for c in node):
            value = tuple(sorted({c.text or '' for c in node}))
        elif node.tag in ('int', 'long') and not len(node) and node.get('value') is not None:
            value = int(node.attrib['value'])
        elif node.tag == 'float' and not len(node) and node.get('value') is not None:
            value = float(node.attrib['value'])
            if value != value:
                value = 'NaN'
        elif node.tag == 'boolean' and not len(node) and node.get('value') in ('true', 'false'):
            value = node.attrib['value'] == 'true'
        else:
            raise ValueError(f'unsupported SharedPreferences element: {node.tag!r}')
        values[key] = (node.tag, value)
    return values


def string(value):
    return isinstance(value, str) and bool(value) and '\x00' not in value


def require_int(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f'{name} must be a nonnegative integer')
    return value


def quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def open_db(root):
    db = root / 'app.sqlite'
    if not db.is_file():
        raise ValueError('snapshot is missing app.sqlite')
    if any(Path(str(db) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('app.sqlite has SQLite sidecars; export a checkpointed standalone copy first')
    con = sqlite3.connect(db.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
    con.execute('PRAGMA query_only = ON')
    con.execute('PRAGMA trusted_schema = OFF')
    return con


def catalog(con, name):
    entry = con.execute("SELECT type, sql FROM sqlite_schema WHERE name = ?", (name,)).fetchone()
    if not entry or entry[0] != 'table' or not entry[1] or entry[1].lstrip().upper().startswith('CREATE VIRTUAL'):
        return {}
    return {row[1]: {'type': row[2].upper(), 'not_null': bool(row[3]), 'pk': row[5]}
            for row in con.execute(f'PRAGMA table_info({quote(name)})')}


def collect(con, table, ids, cols, label):
    result = {}
    qcols = ', '.join(map(quote, ids + cols))
    for n, row in enumerate(con.execute(f'SELECT {qcols} FROM {quote(table)} LIMIT {MAX_ROWS + 1}')):
        if n == MAX_ROWS:
            raise ValueError(f'{label} table {table!r} exceeds {MAX_ROWS:,} rows')
        key = tuple(row[:len(ids)])
        if None in key or key in result:
            raise ValueError(f'{label} table {table!r} has a null or duplicate row key')
        result[key] = tuple((type(v).__name__, v) for v in row[len(ids):])
    return result


def parse_contract(contract):
    if not isinstance(contract, dict) or set(contract) - {'schema_before','schema_after','tables','prefs'}:
        raise ValueError('unknown or invalid contract fields')
    before = require_int(contract.get('schema_before'), 'schema_before')
    after = require_int(contract.get('schema_after'), 'schema_after')
    if after <= before:
        raise ValueError('schema_after must be greater than schema_before')
    rules = contract.get('tables')
    if not isinstance(rules, dict) or not rules:
        raise ValueError('tables must specify at least one table')
    pref_rules = contract.get('prefs', {})
    if not isinstance(pref_rules, dict) or not all(string(k) and string(v) for k,v in pref_rules.items()):
        raise ValueError('prefs must map old keys to new keys')
    for name, rule in rules.items():
        if not string(name) or not isinstance(rule, dict) or set(rule) - {'keys','preserve','new_columns','allow_new_rows'}:
            raise ValueError('invalid table contract')
        keys, preserve, added = rule.get('keys'), rule.get('preserve', {}), rule.get('new_columns', {})
        if not isinstance(keys,list) or not keys or not all(string(k) for k in keys) or len(keys) != len(set(keys)):
            raise ValueError(f'{name!r}: keys must list unique column names')
        if not isinstance(preserve,dict) or not all(string(k) and string(v) for k,v in preserve.items()):
            raise ValueError(f'{name!r}: preserve must map old columns to new columns')
        if not isinstance(added,dict) or not all(string(k) and type(v) in (str,int,float,type(None)) for k,v in added.items()):
            raise ValueError(f'{name!r}: new_columns must map names to scalar SQLite values')
        after_names = keys + list(preserve.values()) + list(added)
        if len(after_names) != len(set(after_names)) or set(keys) & preserve.keys():
            raise ValueError(f'{name!r}: column rules overlap')
        if not preserve and not added:
            raise ValueError(f'{name!r}: specify a preserved or newly backfilled column')
        if type(rule.get('allow_new_rows', False)) is not bool:
            raise ValueError(f'{name!r}: allow_new_rows must be boolean')
    return before, after, rules, pref_rules


def metadata(root):
    data = document(root / 'app.json')
    if not isinstance(data,dict) or not string(data.get('package')):
        raise ValueError('app.json must declare a package')
    return data['package'], require_int(data.get('versionCode'), 'versionCode')


def inspect(old_root, new_root, contract):
    schema1, schema2, rules, pref_rules = parse_contract(contract)
    package1, version1 = metadata(old_root)
    package2, version2 = metadata(new_root)
    if package1 != package2:
        raise ValueError('snapshots refer to different package names')
    checks = []

    def check(name, passed, **details):
        checks.append({'check': name, 'passed': passed, **details})

    check('version advanced', version2 > version1, before=version1, after=version2)
    with closing(open_db(old_root)) as old, closing(open_db(new_root)) as new:
        integrity_ok = []
        for side, db, expected in [('before', old, schema1), ('after', new, schema2)]:
            actual = db.execute('PRAGMA user_version').fetchone()[0]
            check(f'{side} schema version', actual == expected, actual=actual, expected=expected)
            intact = db.execute('PRAGMA quick_check(1)').fetchone() == ('ok',)
            integrity_ok.append(intact)
            check(f'{side} SQLite integrity', intact)
        if all(integrity_ok):
            for name, rule in sorted(rules.items()):
                keys = rule['keys']
                preserve, added = rule.get('preserve', {}), rule.get('new_columns', {})
                old_cols, new_cols = list(preserve), list(preserve.values()) + list(added)
                old_schema, new_schema = catalog(old, name), catalog(new, name)
                missing_old = sorted(set(keys+old_cols) - old_schema.keys())
                missing_new = sorted(set(keys+new_cols) - new_schema.keys())
                check(f'{name} required columns', not (missing_old or missing_new),
                      missing_before=missing_old, missing_after=missing_new)
                if missing_old or missing_new:
                    continue
                check(f'{name} declared primary key',
                      all([k for k in sorted(s, key=lambda c:s[c]['pk']) if s[k]['pk']] == keys
                          for s in (old_schema, new_schema)))
                old_rows = collect(old, name, keys, old_cols, 'before')
                new_rows = collect(new, name, keys, new_cols, 'after')
                old_ids, new_ids = old_rows.keys(), new_rows.keys()
                common = old_ids & new_ids
                missing, added_count = len(old_ids-new_ids), len(new_ids-old_ids)
                changes = sum(old_rows[k] != new_rows[k][:len(old_cols)] for k in common)
                expected = tuple((type(v).__name__,v) for v in added.values())
                wrong_defaults = sum(new_rows[k][len(old_cols):] != expected for k in common)
                check(f'{name} retained row identities',
                      missing == 0 and (rule.get('allow_new_rows', False) or added_count == 0),
                      before_rows=len(old_ids), after_rows=len(new_ids), missing_rows=missing, unexpected_or_new_rows=added_count)
                check(f'{name} preserved values', changes == 0, changed_rows=changes, compared_rows=len(common))
                if added:
                    check(f'{name} migration backfill', wrong_defaults == 0, wrong_rows=wrong_defaults,
                          compared_rows=len(common), columns=list(added))
    if pref_rules:
        old_prefs, new_prefs = prefs(old_root/'prefs.xml'), prefs(new_root/'prefs.xml')
        for old_key, new_key in sorted(pref_rules.items()):
            exists = old_key in old_prefs and new_key in new_prefs
            check(f'preference {old_key} -> {new_key}', exists and old_prefs[old_key] == new_prefs[new_key],
                  before_present=old_key in old_prefs, after_present=new_key in new_prefs)
    return {'package':package1, 'passed':all(c['passed'] for c in checks), 'checks':checks}


def ascii_safe(text):
    return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, help='before snapshot directory')
    parser.add_argument('after', type=Path, help='after snapshot directory')
    parser.add_argument('--contract', type=Path, required=True, help='JSON file declaring preservation checks')
    parser.add_argument('--json', action='store_true', help='emit a machine-readable report')
    args = parser.parse_args(argv)
    try:
        result = inspect(args.before, args.after, document(args.contract))
    except (OSError, ValueError, sqlite3.Error, ET.ParseError, OverflowError, RecursionError) as err:
        print(f'upgrade-lab: {ascii_safe(str(err))}', file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        print(f"Upgrade {'PASS' if result['passed'] else 'FAIL'}: {ascii_safe(result['package'])}")
        for c in result['checks']:
            detail = {k:v for k,v in c.items() if k not in ('check','passed')}
            print(f"  {'PASS' if c['passed'] else 'FAIL'}  {ascii_safe(c['check'])}  {json.dumps(detail)}")
    return 0 if result['passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
