from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


class BusyError(RuntimeError):
    pass


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'discovery.sqlite'
        with self.session() as c:
            c.executescript('''PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS author(key TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS post(key TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(key,id));
            CREATE TABLE IF NOT EXISTS edge(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS scan(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS assessment(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS feedback(key TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS run(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS claim_ledger(
                claim_id TEXT PRIMARY KEY,
                author_key TEXT NOT NULL,
                post_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                stance TEXT NOT NULL,
                origin_mode TEXT NOT NULL,
                published_at TEXT NOT NULL,
                frozen_at TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_claim_ledger_author ON claim_ledger(author_key);
            CREATE TABLE IF NOT EXISTS price_cache(
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL NOT NULL,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(symbol, trade_date)
            );
            CREATE TABLE IF NOT EXISTS sent_author_history(
                author_key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_norm TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                batch_id TEXT NOT NULL
            );''')
        self._chmod_db_files()

    def _chmod_db_files(self):
        for suffix in ('', '-wal', '-shm'):
            candidate = Path(str(self.db) + suffix)
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def connect(self):
        conn = sqlite3.connect(str(self.db), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        return conn

    @contextlib.contextmanager
    def session(self):
        conn = self.connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def lock(self):
        with (self.root / 'task.lock').open('a') as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BusyError('已有发现或评估任务正在运行')
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def put(self, table, key, payload):
        if table not in {'author', 'edge', 'scan', 'assessment', 'feedback', 'run'}:
            raise ValueError('invalid table')
        column = 'key' if table in {'author', 'feedback'} else 'id'
        with self.session() as c:
            c.execute(
                'INSERT OR REPLACE INTO ' + table + '(' + column + ',payload) VALUES(?,?)',
                (key, json.dumps(payload, ensure_ascii=False)),
            )

    def get(self, table, key):
        if table not in {'author', 'edge', 'scan', 'assessment', 'feedback', 'run'}:
            raise ValueError('invalid table')
        column = 'key' if table in {'author', 'feedback'} else 'id'
        with self.session() as c:
            r = c.execute('SELECT payload FROM ' + table + ' WHERE ' + column + '=?', (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def all(self, table):
        if table not in {'author', 'edge', 'scan', 'assessment', 'feedback', 'run'}:
            raise ValueError('invalid table')
        with self.session() as c:
            return [json.loads(r[0]) for r in c.execute('SELECT payload FROM ' + table + ' ORDER BY rowid')]

    def all_keyed(self, table):
        if table not in {'author', 'feedback'}:
            raise ValueError('invalid table')
        with self.session() as c:
            return {r[0]: json.loads(r[1]) for r in c.execute('SELECT key, payload FROM ' + table)}

    def all_posts_by_author(self):
        grouped = {}
        with self.session() as c:
            for key, payload in c.execute('SELECT key, payload FROM post'):
                grouped.setdefault(key, []).append(json.loads(payload))
        return grouped

    def author(self, author):
        old = self.get('author', author['key']) or {}
        incoming = {k: v for k, v in author.items() if v is not None}
        if incoming.get('name') == incoming.get('uid') and old.get('name'):
            incoming.pop('name', None)
        old.update(incoming)
        old['observed_at'] = now()
        self.put('author', old['key'], old)

    def posts(self, key):
        with self.session() as c:
            return [json.loads(r[0]) for r in c.execute('SELECT payload FROM post WHERE key=?', (key,))]

    def save_posts(self, key, posts):
        with self.session() as c:
            for post in posts:
                old = c.execute('SELECT payload FROM post WHERE key=? AND id=?', (key, post['post_id'])).fetchone()
                first = json.loads(old[0]).get('discovered_at') if old else now()
                post['discovered_at'] = first
                c.execute('INSERT OR REPLACE INTO post VALUES(?,?,?)', (key, post['post_id'], json.dumps(post, ensure_ascii=False)))

    # --- Phase C/D: Immutable claim ledger & price cache ---

    def freeze_claim(self, claim):
        """Insert a claim once; never overwrite frozen original fields for PIT integrity."""
        claim_id = claim['claim_id']
        with self.session() as c:
            c.execute(
                '''INSERT OR IGNORE INTO claim_ledger
                   (claim_id, author_key, post_id, asset_id, stance, origin_mode, published_at, frozen_at, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    claim_id,
                    claim['author_key'],
                    claim['post_id'],
                    claim['asset_id'],
                    claim['stance'],
                    claim.get('origin_mode', 'live_pit_shadow'),
                    claim['published_at'],
                    claim.get('frozen_at') or now(),
                    json.dumps(claim, ensure_ascii=False),
                ),
            )

    def update_claim_settlement(self, claim_id, settlement):
        """Update only settlement results on an existing ledger entry without altering frozen fields."""
        with self.session() as c:
            row = c.execute('SELECT payload FROM claim_ledger WHERE claim_id=?', (claim_id,)).fetchone()
            if not row:
                return False
            data = json.loads(row[0])
            previous = data.get('settlement') or {}
            if previous and previous.get('verifier_version') != settlement.get('verifier_version'):
                data.setdefault('previous_settlements', []).append(dict(
                    version=previous.get('verifier_version', 'claim-verifier-v1.0'),
                    settled_at=data.get('settled_at'), settlement=previous))
            data['settlement'] = settlement
            data['settled_at'] = now()
            c.execute(
                'UPDATE claim_ledger SET payload=? WHERE claim_id=?',
                (json.dumps(data, ensure_ascii=False), claim_id),
            )
            return True

    def claims_by_author(self, author_key, origin_mode=None):
        with self.session() as c:
            if origin_mode:
                rows = c.execute(
                    'SELECT payload FROM claim_ledger WHERE author_key=? AND origin_mode=? ORDER BY published_at',
                    (author_key, origin_mode),
                ).fetchall()
            else:
                rows = c.execute(
                    'SELECT payload FROM claim_ledger WHERE author_key=? ORDER BY published_at',
                    (author_key,),
                ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def all_claims(self, origin_mode=None):
        with self.session() as c:
            if origin_mode:
                rows = c.execute(
                    'SELECT payload FROM claim_ledger WHERE origin_mode=? ORDER BY published_at',
                    (origin_mode,),
                ).fetchall()
            else:
                rows = c.execute('SELECT payload FROM claim_ledger ORDER BY published_at').fetchall()
        return [json.loads(r[0]) for r in rows]

    def price_adjustment(self, symbol):
        with self.session() as c:
            sources = {r[0] for r in c.execute('SELECT DISTINCT source FROM price_cache WHERE symbol=?', (symbol,))}
        return '前复权' if sources == {'tencent_qfq'} else '未知'

    def get_price_series(self, symbol):
        with self.session() as c:
            rows = c.execute(
                'SELECT trade_date, close FROM price_cache WHERE symbol=? ORDER BY trade_date',
                (symbol,),
            ).fetchall()
        return [(r[0], float(r[1])) for r in rows]

    def save_price_series(self, symbol, rows, source='public_kline'):
        ts = now()
        with self.session() as c:
            c.executemany(
                'INSERT OR REPLACE INTO price_cache(symbol, trade_date, close, source, updated_at) VALUES(?,?,?,?,?)',
                [(symbol, str(d), float(px), source, ts) for d, px in rows if d and px is not None and float(px) > 0],
            )

    def record_sent_authors(self, rows, batch_id=''):
        """Permanently record recommended authors so they are never pushed again."""
        import re
        import unicodedata
        ts = now()
        entries = []
        for row in rows or []:
            a = row.get('author') if isinstance(row, dict) and 'author' in row else row
            if not isinstance(a, dict) or not a.get('key'):
                continue
            nm = str(a.get('name') or '')
            s = re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', nm).casefold())
            norm = '' if s.isdigit() else s
            entries.append((a['key'], nm[:100], norm, ts, str(batch_id or '')))
        if not entries:
            return
        with self.session() as c:
            c.executemany(
                'INSERT OR IGNORE INTO sent_author_history(author_key, name, name_norm, sent_at, batch_id) VALUES(?,?,?,?,?)',
                entries,
            )

    def sent_author_history(self):
        with self.session() as c:
            rows = c.execute('SELECT author_key, name_norm FROM sent_author_history').fetchall()
        keys = {r[0] for r in rows if r[0]}
        names = {r[1] for r in rows if r[1]}
        return keys, names
