# Android Upgrade Lab

A host-side evidence checker for Android app upgrades. It answers a question a successful install or a green schema-version check can't: **did the upgrade preserve the rows and settings it promised to preserve?**

Compare staged before/after snapshots of a debuggable test app's Room/SQLite database and SharedPreferences. Describe your retention rules in JSON and get a CI-friendly pass/fail report. Reports contain names and counts, not row IDs, row values, or preference values. Requires Python 3.10+; no pip packages, Android SDK, or network.

## Reproduce the demo

The fixture generator actually creates a version-1 SQLite DB, copies it, and runs a table rebuild to version 2. It also emits Android-shaped preference XML. Its `--broken` case simulates data loss **with the same correct version code and schema version**.

```sh
work=$(mktemp -d)
python3 examples/make_demo.py "$work/good"
python3 upgrade_lab.py "$work/good/before" "$work/good/after" \
  --contract examples/contract.json

python3 examples/make_demo.py "$work/bad" --broken
python3 upgrade_lab.py "$work/bad/before" "$work/bad/after" \
  --contract examples/contract.json --json
# Expected: exit 2, one missing notes row and one changed notes row.
```

Use exit **0** for pass, **2** for failed checks, and **1** for missing, unsupported, or invalid input.

## Bring your own test evidence

Collect evidence from a test app and synthetic account you control. Capture one snapshot before the app update and one after the upgraded app has opened its DB and run its migration. This tool checks those artifacts; it does not drive the device, sign or install an APK, or compile Room code.

Each snapshot directory should contain:

| File | Format |
| --- | --- |
| `app.json` | Example: `{"package":"example.myapp","versionCode":101}` |
| `app.sqlite` | Read-only input copy of a standalone SQLite database. Export consistently via SQLite backup or checkpoint and close the fixture before copying; don't copy a live WAL database file in isolation. Sidecars are rejected. |
| `prefs.xml` | UTF-8 Android SharedPreferences XML; required only if the contract checks preferences. |

Use [the demo contract](examples/contract.json) as a template:

- `schema_before`, `schema_after`: expected SQLite `user_version` integers.
- `tables.<name>.keys`: primary-key columns in declared order. Composite keys work.
- `preserve`: old-to-new column map, including identity mappings for columns that retain their names. Values are compared by SQLite storage type and content.
- `new_columns`: expected backfill values for surviving rows, not SQL default expressions.
- `allow_new_rows`: defaults to false; set true for migrations that legitimately seed rows.
- `prefs`: old-to-new preference-key map; typed values must match. String-set ordering does not matter.

## Scope

Designed for a small, known seed of synthetic upgrade data (up to 50,000 rows per checked table and 1 MiB per text input). It checks version advancement, database quick integrity, selected primary keys and values, backfills, and selected preferences. It doesn't compare indexes, triggers, encryption, Room identity hashes, app signatures, or full Android framework behavior. Keep fixture snapshots private; ship only deliberately synthetic examples. Tests use host SQLite, not an emulator.

```sh
python3 -m unittest -v
```
