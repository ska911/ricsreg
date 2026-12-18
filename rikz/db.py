import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  chat_id INTEGER PRIMARY KEY,
  login TEXT, pw_enc TEXT,
  state TEXT DEFAULT 'consent', tmp TEXT DEFAULT '{}',
  active INTEGER DEFAULT 0,          -- 1 = мониторинг включён
  login_ok INTEGER DEFAULT 0,
  interval_min INTEGER DEFAULT 5,
  status_min INTEGER DEFAULT 360,    -- периодический отчёт, 0 = выкл
  screens INTEGER DEFAULT 1,         -- присылать скриншоты
  next_check REAL DEFAULT 0, last_status REAL DEFAULT 0,
  created REAL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER, subject TEXT, lang TEXT, region TEXT, point TEXT, date TEXT DEFAULT '',
  auto_book INTEGER DEFAULT 0, active INTEGER DEFAULT 1,
  checks INTEGER DEFAULT 0, unknown_streak INTEGER DEFAULT 0,
  next_check REAL DEFAULT 0, last_shot REAL DEFAULT 0, last_unknown REAL DEFAULT 0,
  last_line TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tasks_chat ON tasks(chat_id);
CREATE TABLE IF NOT EXISTS points_cache (
  key TEXT PRIMARY KEY,              -- предмет|язык|область
  points TEXT, fetched REAL
);
"""

USER_FIELDS = {"login", "pw_enc", "state", "tmp", "active", "login_ok", "interval_min",
               "status_min", "screens", "next_check", "last_status"}
TASK_FIELDS = {"active", "checks", "unknown_streak", "next_check", "last_shot", "last_unknown", "last_line"}


class DB:
    def __init__(self, path: str):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self.c.commit()

    # --- users ---------------------------------------------------------
    def get_user(self, chat_id: int):
        r = self.c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        return dict(r) if r else None

    def create_user(self, chat_id: int):
        self.c.execute("INSERT OR IGNORE INTO users(chat_id, created) VALUES (?,?)", (chat_id, time.time()))
        self.c.commit()
        return self.get_user(chat_id)

    def set_user(self, chat_id: int, **kw):
        assert set(kw) <= USER_FIELDS, kw
        if not kw:
            return
        sql = ", ".join(f"{k}=?" for k in kw)
        self.c.execute(f"UPDATE users SET {sql} WHERE chat_id=?", (*kw.values(), chat_id))
        self.c.commit()

    def count_users(self) -> int:
        return self.c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def delete_user(self, chat_id: int):
        self.c.execute("DELETE FROM tasks WHERE chat_id=?", (chat_id,))
        self.c.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))
        self.c.commit()

    def due_users(self, now: float):
        rows = self.c.execute(
            "SELECT * FROM users WHERE active=1 AND login_ok=1 AND next_check<=? "
            "AND EXISTS (SELECT 1 FROM tasks t WHERE t.chat_id=users.chat_id AND t.active=1)", (now,)
        ).fetchall()
        return [dict(r) for r in rows]

    def stats(self):
        q = lambda s: self.c.execute(s).fetchone()[0]
        return {"users": q("SELECT COUNT(*) FROM users"),
                "active_users": q("SELECT COUNT(*) FROM users WHERE active=1 AND login_ok=1"),
                "active_tasks": q("SELECT COUNT(*) FROM tasks WHERE active=1")}

    # --- tmp (черновик диалога) ------------------------------------------
    def tmp(self, chat_id: int) -> dict:
        u = self.get_user(chat_id)
        try:
            return json.loads(u["tmp"]) if u else {}
        except Exception:
            return {}

    def set_tmp(self, chat_id: int, data: dict):
        self.set_user(chat_id, tmp=json.dumps(data, ensure_ascii=False))

    # --- tasks ---------------------------------------------------------
    def add_task(self, chat_id: int, t: dict) -> int:
        cur = self.c.execute(
            "INSERT INTO tasks(chat_id, subject, lang, region, point, date, auto_book) VALUES (?,?,?,?,?,?,?)",
            (chat_id, t["subject"], t["lang"], t["region"], t["point"], t.get("date", ""), int(t.get("auto_book", 0))),
        )
        self.c.commit()
        return cur.lastrowid

    def tasks(self, chat_id: int, only_due: float | None = None):
        sql, args = "SELECT * FROM tasks WHERE chat_id=? AND active=1", [chat_id]
        if only_due is not None:
            sql += " AND next_check<=?"
            args.append(only_due)
        return [dict(r) for r in self.c.execute(sql + " ORDER BY id", args).fetchall()]

    def all_tasks(self, chat_id: int):
        return [dict(r) for r in self.c.execute("SELECT * FROM tasks WHERE chat_id=? ORDER BY id", (chat_id,))]

    def get_task(self, chat_id: int, task_id: int):
        r = self.c.execute("SELECT * FROM tasks WHERE id=? AND chat_id=?", (task_id, chat_id)).fetchone()
        return dict(r) if r else None

    def set_task(self, task_id: int, **kw):
        assert set(kw) <= TASK_FIELDS, kw
        sql = ", ".join(f"{k}=?" for k in kw)
        self.c.execute(f"UPDATE tasks SET {sql} WHERE id=?", (*kw.values(), task_id))
        self.c.commit()

    def delete_task(self, chat_id: int, task_id: int):
        self.c.execute("DELETE FROM tasks WHERE id=? AND chat_id=?", (task_id, chat_id))
        self.c.commit()

    # --- кэш списка пунктов ------------------------------------------------
    def get_points(self, key: str, max_age: float) -> list[str] | None:
        r = self.c.execute("SELECT points, fetched FROM points_cache WHERE key=?", (key,)).fetchone()
        if r and time.time() - r["fetched"] < max_age:
            try:
                return json.loads(r["points"])
            except Exception:
                return None
        return None

    def set_points(self, key: str, points: list[str]):
        self.c.execute("INSERT OR REPLACE INTO points_cache(key, points, fetched) VALUES (?,?,?)",
                       (key, json.dumps(points, ensure_ascii=False), time.time()))
        self.c.commit()
