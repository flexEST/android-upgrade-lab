"""Create synthetic evidence by running a real SQLite migration on a copy."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3

SCHEMA = """
CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL, pinned INTEGER NOT NULL);
INSERT INTO notes VALUES (101, 'not my production data', 1), (102, 'synthetic note', 0);
PRAGMA user_version = 1;
"""

MIGRATION = """
BEGIN;
CREATE TABLE notes_next (
    id INTEGER PRIMARY KEY, content TEXT NOT NULL, pinned INTEGER NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);
INSERT INTO notes_next(id,content,pinned) SELECT id,body,pinned FROM notes;
DROP TABLE notes;
ALTER TABLE notes_next RENAME TO notes;
PRAGMA user_version = 2;
COMMIT;
"""


def make(root, broken=False):
    before, after = root/'before', root/'after'
    if before.exists() or after.exists():
        raise ValueError('demo requires a directory without before or after snapshots')
    before.mkdir(parents=True)
    after.mkdir()
    for version, dest in [(100,before),(101,after)]:
        (dest/'app.json').write_text(json.dumps({'package':'example.upgradedemo', 'versionCode':version})+'\n', encoding='utf8')
    old_name = before/'app.sqlite'
    with closing(sqlite3.connect(old_name)) as database:
        database.executescript(SCHEMA)
    new_name = after/'app.sqlite'
    shutil.copyfile(old_name, new_name)
    with closing(sqlite3.connect(new_name)) as database:
        database.executescript(MIGRATION)
        if broken:
            database.execute("UPDATE notes SET content = '' WHERE id = 101")
            database.execute('DELETE FROM notes WHERE id = 102')
            database.commit()
    (before/'prefs.xml').write_text(
        '<map><boolean name="use_dark_mode" value="true"/>'
        '<set name="favorite_filters"><string>pinned</string><string>today</string></set></map>\n', encoding='utf8')
    (after/'prefs.xml').write_text(
        '<map><boolean name="dark_mode" value="true"/>'
        '<set name="favorite_filters"><string>today</string><string>pinned</string></set></map>\n', encoding='utf8')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('directory', type=Path)
    p.add_argument('--broken', action='store_true', help='simulate data loss despite the correct schema version')
    a = p.parse_args()
    try:
        make(a.directory, a.broken)
    except (ValueError,OSError) as err:
        p.error(str(err))
