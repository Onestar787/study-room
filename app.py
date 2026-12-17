"""校园自习空间智能预约与空闲座位共享系统 —— 最小可运行版本（单文件 Flask + SQLite）

新手阅读顺序：
1. 看下面的建表语句（users / zones / seats / reservations / announcements / waitlist / notifications / admin_logs 八张表）
2. 看 login 路由：登录即注册
3. 看 seats 路由：算出每个座位当前是 空闲 / 我已预约 / 已被预约 / 维修，并生成占用时间条
4. 看 reserve 路由：核心业务规则——同一座位同一天时间重叠的预约只能有一条
5. 看 fulfill_waitlist：候补按登记顺序自动分配；看 credit_status：超时未签到的信用惩罚
"""
import csv
import hashlib
import hmac
import io
import os
import secrets
import sqlite3
import threading
import webbrowser
from datetime import date, datetime, timedelta
from datetime import time as dtime
from functools import wraps

from flask import (Flask, Response, flash, g, redirect, render_template,
                   request, session, url_for)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 数据库路径：本地默认项目目录下的 study.db，部署时可用环境变量 DB_PATH 指到别处
DB_PATH = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "study.db")

# 业务参数
MAX_ADVANCE_DAYS = 1      # 最多提前几天预约（0=只能约当天，1=今天和明天）
DAILY_LIMIT = 3           # 每人每天最多几条有效预约
CHECKIN_EARLY_MIN = 15    # 开始前多少分钟可以签到
CHECKIN_GRACE_MIN = 30    # 开始后多少分钟内必须签到，超时自动释放
DEFAULT_ROWS = "ABCD"     # 新建区域默认排数
DEFAULT_COLS = 6          # 新建区域默认每排座位数
CREDIT_WINDOW_DAYS = 7    # 信用统计窗口：近 7 天
CREDIT_LIMIT = 3          # 近 7 天超时释放达到几次就暂停预约
CREDIT_BAN_DAYS = 7       # 暂停预约的天数

# 开放时间与时间粒度：每天 08:00-22:00，开始/结束时间按 30 分钟一档选择
OPEN_TIME = "08:00"
CLOSE_TIME = "22:00"
STEP_MINUTES = 30


def parse_hm(text):
    """把 '08:30' 转成分钟数 510，方便做加减和比较"""
    h, m = map(int, text.split(":"))
    return h * 60 + m


def fmt_hm(minutes):
    """把分钟数 510 转回 '08:30'"""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


OPEN_MIN = parse_hm(OPEN_TIME)
CLOSE_MIN = parse_hm(CLOSE_TIME)


def time_options(start, end):
    """生成下拉框选项：['08:00', '08:30', ..., '22:00']"""
    return [fmt_hm(m) for m in range(parse_hm(start), parse_hm(end) + 1, STEP_MINUTES)]


def normalize_window(start, end):
    """把传来的开始/结束时间修正成合法窗口：30 分钟整档、在开放时间内、结束晚于开始，否则默认 2 小时"""
    def to_min(text):
        try:
            return parse_hm(text)
        except (AttributeError, ValueError):
            return None

    s, e = to_min(start), to_min(end)
    if s is None or s < OPEN_MIN or s > CLOSE_MIN - STEP_MINUTES:
        s = OPEN_MIN
    s = (s // STEP_MINUTES) * STEP_MINUTES
    if e is None or e <= s or e > CLOSE_MIN:
        e = min(s + 120, CLOSE_MIN)
    return fmt_hm(s), fmt_hm(e)


def default_window(day):
    """没选时间时的默认窗口：今天从下一个 30 分钟档开始约 2 小时；其他日期默认 08:00-10:00"""
    start = OPEN_MIN
    if day == date.today().isoformat():
        now_min = datetime.now().hour * 60 + datetime.now().minute
        start = ((now_min + STEP_MINUTES - 1) // STEP_MINUTES) * STEP_MINUTES
        start = max(OPEN_MIN, min(start, CLOSE_MIN - STEP_MINUTES))
    end = min(start + 120, CLOSE_MIN)
    return fmt_hm(start), fmt_hm(end)


def windows_overlap(slot_a, slot_b):
    """判断两个 'HH:MM-HH:MM' 时段是否重叠（补零后的时间字符串可以直接按字符串比大小）"""
    a1, a2 = slot_a.split("-")
    b1, b2 = slot_b.split("-")
    return a1 < b2 and b1 < a2


def validate_slot(slot):
    """校验时间窗口 'HH:MM-HH:MM'：合法返回 (规范化后的 slot, None)，不合法返回 (None, 错误提示)"""
    try:
        s_str, e_str = slot.split("-")
        s_min, e_min = parse_hm(s_str), parse_hm(e_str)
    except (AttributeError, ValueError):
        return None, "时间格式不正确"
    if s_min < OPEN_MIN or e_min > CLOSE_MIN or s_min >= e_min:
        return None, f"开放时间是 {OPEN_TIME}-{CLOSE_TIME}，结束时间要晚于开始时间"
    if s_min % STEP_MINUTES or e_min % STEP_MINUTES:
        return None, f"开始和结束时间要选 {STEP_MINUTES} 分钟的整档（如 08:00、08:30）"
    return f"{fmt_hm(s_min)}-{fmt_hm(e_min)}", None


START_OPTIONS = time_options(OPEN_TIME, fmt_hm(CLOSE_MIN - STEP_MINUTES))  # 08:00 ~ 21:30
END_OPTIONS = time_options(fmt_hm(OPEN_MIN + STEP_MINUTES), CLOSE_TIME)    # 08:30 ~ 22:00

app = Flask(__name__)
# 部署时用环境变量 SECRET_KEY 覆盖（本地不设就用默认值）
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-please-change")


# ---------------------------------------------------------------- 数据库连接
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row  # 让查询结果可以像字典一样用 db["字段名"]
        g.db.execute("PRAGMA foreign_keys = ON")
        # 并发加固：多人同时预约时如果遇到写锁，最多等 5 秒而不是立刻报 database is locked
        g.db.execute("PRAGMA busy_timeout = 5000")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def csrf_token():
    """生成/读取当前会话的 CSRF 令牌：所有 POST 表单都要带上它，防止跨站伪造提交"""
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        session["_csrf"] = token
    return token


@app.before_request
def _csrf_protect():
    """所有 POST 请求先校验 CSRF 令牌，不通过就拒绝执行（页面过期时提示刷新）"""
    if request.method == "POST":
        sent = request.form.get("_csrf", "")
        expected = session.get("_csrf", "")
        if not expected or not sent or not hmac.compare_digest(sent, expected):
            flash("页面已过期或请求来源不可信，请刷新页面后重试")
            return redirect(url_for("seats") if session.get("user_id") else url_for("login"))


def hash_password(password, salt=None):
    """把密码加盐后做哈希再存，数据库里不保存明文密码。
    存储格式：'盐$哈希'，同一个密码每次注册得到的哈希都不同。"""
    salt = salt or secrets.token_hex(8)
    digest = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def verify_password(password, stored):
    """校验密码；兼容老版本没有盐的 sha256 哈希（登录成功后会顺手升级）"""
    if "$" in stored:
        salt, _ = stored.split("$", 1)
        return hmac.compare_digest(hash_password(password, salt), stored)
    return hmac.compare_digest(hashlib.sha256(password.encode("utf-8")).hexdigest(), stored)


# ---------------------------------------------------------------- 通知与信用
def notify(db, user_id, content, link=None):
    """给某个用户写一条站内消息（不单独 commit，由调用方一起提交）
    link 为消息关联的站内地址（如 /my#res-12），点消息可跳过去"""
    db.execute(
        "INSERT INTO notifications (user_id, content, is_read, link, created_at) VALUES (?, ?, 0, ?, ?)",
        (user_id, content, link, datetime.now().isoformat(timespec="seconds")),
    )


def admin_log(db, action):
    """记录管理员操作日志（和业务改动一起提交）"""
    db.execute(
        "INSERT INTO admin_logs (admin_id, action, created_at) VALUES (?, ?, ?)",
        (session.get("user_id"), action, datetime.now().isoformat(timespec="seconds")),
    )


def credit_status(db, user_id):
    """信用规则：近 7 天内超时未签到被自动释放累计达到 3 次，暂停预约 7 天
    （从最近一次超时释放的预约日期起算，到期自动恢复）。"""
    since = (date.today() - timedelta(days=CREDIT_WINDOW_DAYS - 1)).isoformat()
    rows = db.execute(
        "SELECT date FROM reservations WHERE user_id = ? AND status = 'expired' AND date >= ?",
        (user_id, since),
    ).fetchall()
    count = len(rows)
    banned_until = None
    if count >= CREDIT_LIMIT:
        last = max(row["date"] for row in rows)
        until = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=CREDIT_BAN_DAYS)
        if date.today() < until:
            banned_until = until.isoformat()
    return {"expired_7d": count, "banned_until": banned_until, "restricted": banned_until is not None}


def checkin_code(reservation_id, day):
    """取座码：按预约编号和日期算出的 6 位数字，当天到馆凭码签到"""
    digest = hashlib.sha256(f"{reservation_id}-{day}-{app.secret_key}".encode("utf-8")).hexdigest()
    return f"{int(digest[:8], 16) % 1000000:06d}"


# ---------------------------------------------------------------- 初始化数据
def init_db():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.execute("PRAGMA busy_timeout = 5000")
    # WAL 日志模式：读写可以同时进行，多人并发预约时不容易出现 database is locked（设置会保存在数据库文件里）
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id TEXT UNIQUE NOT NULL,          -- 学号
            name       TEXT NOT NULL,                 -- 姓名
            password   TEXT NOT NULL,                 -- 密码哈希
            is_admin   INTEGER NOT NULL DEFAULT 0     -- 是否管理员
        );

        CREATE TABLE IF NOT EXISTS zones (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL,                   -- 区域名，如 一号自习室
            building TEXT NOT NULL                    -- 楼栋，如 图书馆 1F
        );

        CREATE TABLE IF NOT EXISTS seats (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            zone_id INTEGER NOT NULL REFERENCES zones(id),
            seat_no TEXT NOT NULL,                    -- 座位号，如 A1
            status  TEXT NOT NULL DEFAULT 'normal'    -- normal 正常 / maintenance 维修
        );

        CREATE TABLE IF NOT EXISTS reservations (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL REFERENCES users(id),
            seat_id    INTEGER NOT NULL REFERENCES seats(id),
            date       TEXT NOT NULL,                 -- 预约日期 2026-12-16
            slot       TEXT NOT NULL,                 -- 预约时段 08:00-10:00
            status     TEXT NOT NULL DEFAULT 'booked',-- booked 已预约 / cancelled 已取消 / expired 超时未签到自动释放
            checked_in INTEGER NOT NULL DEFAULT 0,    -- 0 未签到 / 1 已签到
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS announcements (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            content    TEXT NOT NULL,                 -- 公告内容
            pinned     INTEGER NOT NULL DEFAULT 0,    -- 1 置顶 / 0 普通
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS waitlist (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL REFERENCES users(id),
            zone_id    INTEGER NOT NULL REFERENCES zones(id),
            seat_id    INTEGER REFERENCES seats(id),    -- 为空表示候补区域任意空位；有值表示指定座位候补
            date       TEXT NOT NULL,                 -- 候补日期
            slot       TEXT NOT NULL,                 -- 候补时段 HH:MM-HH:MM
            status     TEXT NOT NULL DEFAULT 'waiting', -- waiting 候补中 / fulfilled 已分配到座位 / cancelled 已取消
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL REFERENCES users(id),
            content    TEXT NOT NULL,                 -- 消息内容
            is_read    INTEGER NOT NULL DEFAULT 0,    -- 0 未读 / 1 已读
            link       TEXT,                          -- 关联的站内地址，如 /my#res-12
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS admin_logs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id   INTEGER REFERENCES users(id),
            action     TEXT NOT NULL,                 -- 管理员做了什么
            created_at TEXT NOT NULL
        );
        """
    )

    # 兼容旧数据库：老版本的 reservations 表没有 checked_in 字段，自动补上
    columns = [row[1] for row in db.execute("PRAGMA table_info(reservations)").fetchall()]
    if "checked_in" not in columns:
        db.execute("ALTER TABLE reservations ADD COLUMN checked_in INTEGER NOT NULL DEFAULT 0")

    # 兼容旧数据库：waitlist 增加 seat_id（指定座位候补），notifications 增加 link（消息跳转）
    wait_cols = [row[1] for row in db.execute("PRAGMA table_info(waitlist)").fetchall()]
    if "seat_id" not in wait_cols:
        db.execute("ALTER TABLE waitlist ADD COLUMN seat_id INTEGER")
    noti_cols = [row[1] for row in db.execute("PRAGMA table_info(notifications)").fetchall()]
    if "link" not in noti_cols:
        db.execute("ALTER TABLE notifications ADD COLUMN link TEXT")
    ann_cols = [row[1] for row in db.execute("PRAGMA table_info(announcements)").fetchall()]
    if "pinned" not in ann_cols:
        db.execute("ALTER TABLE announcements ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")

    # 首次运行才写入演示数据
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        db.execute(
            "INSERT INTO users (student_id, name, password, is_admin) VALUES (?, ?, ?, 1)",
            ("admin", "管理员", hash_password("admin123")),
        )

    if db.execute("SELECT COUNT(*) FROM zones").fetchone()[0] == 0:
        zones = [
            ("一号自习室", "图书馆 1F"),
            ("研习区 A 区", "教学楼 3F"),
            ("静音自习区", "学生活动中心 2F"),
        ]
        for name, building in zones:
            cur = db.execute(
                "INSERT INTO zones (name, building) VALUES (?, ?)", (name, building)
            )
            zone_id = cur.lastrowid
            # 每个区域 4 排 × 6 列，共 24 个座位，编号 A1 ~ D6
            for r in "ABCD":
                for c in range(1, 7):
                    status = "maintenance" if (r == "D" and c == 6) else "normal"
                    db.execute(
                        "INSERT INTO seats (zone_id, seat_no, status) VALUES (?, ?, ?)",
                        (zone_id, f"{r}{c}", status),
                    )

    if db.execute("SELECT COUNT(*) FROM announcements").fetchone()[0] == 0:
        db.execute(
            "INSERT INTO announcements (content, created_at) VALUES (?, ?)",
            (
                "欢迎使用自习室预约系统：当天预约请在时段开始 30 分钟内到「我的预约」签到，超时未签到的座位会自动释放给其他同学。",
                datetime.now().isoformat(timespec="seconds"),
            ),
        )

    db.commit()
    db.close()


# ---------------------------------------------------------------- 时段与自动释放
def slot_start(slot):
    """把 '08:00-10:00' 转成当天的开始时间 time(8, 0)"""
    h, m = map(int, slot.split("-")[0].split(":"))
    return dtime(h, m)


def release_expired_reservations(db):
    """智能释放：今天已开始的时段，开始 30 分钟后仍未签到的预约自动作废，把座位共享给其他同学。
    释放出来的座位会立刻按候补登记顺序分给候补同学。"""
    now = datetime.now()
    today = now.date().isoformat()
    rows = db.execute(
        "SELECT id, user_id, seat_id, slot FROM reservations WHERE date = ? AND status = 'booked' AND checked_in = 0",
        (today,),
    ).fetchall()
    changed = 0
    freed = []
    for row in rows:
        deadline = datetime.combine(now.date(), slot_start(row["slot"])) + timedelta(minutes=CHECKIN_GRACE_MIN)
        if now > deadline:
            db.execute("UPDATE reservations SET status = 'expired' WHERE id = ?", (row["id"],))
            notify(
                db,
                row["user_id"],
                f"你 {today} {row['slot']} 的预约超时未签到，座位已自动释放给其他同学；"
                f"近 {CREDIT_WINDOW_DAYS} 天超时释放满 {CREDIT_LIMIT} 次将暂停预约 {CREDIT_BAN_DAYS} 天。",
                link="/my",
            )
            freed.append(row)
            changed += 1
    if changed:
        db.commit()
        for row in freed:
            fulfill_waitlist(db, row["seat_id"], today, row["slot"])
    return changed


def fulfill_waitlist(db, seat_id, day, freed_slot):
    """候补自动分配：某个座位在 day 这天的 freed_slot 时段被释放后，
    按登记顺序找第一个「候补时段和它重叠、且座位在自己要的整个时间段都空闲」的候补同学，自动帮他约上并通知。
    成功返回被分配的同学 user_id，没人可分配返回 None。"""
    seat = db.execute("SELECT * FROM seats WHERE id = ?", (seat_id,)).fetchone()
    if seat is None or seat["status"] == "maintenance":
        return None
    if day < date.today().isoformat():
        return None
    candidates = db.execute(
        "SELECT * FROM waitlist WHERE zone_id = ? AND date = ? AND status = 'waiting' ORDER BY id",
        (seat["zone_id"], day),
    ).fetchall()
    for w in candidates:
        # 指定座位候补：只等这一个座位；区域候补则这个区域内任意座位空出来都行
        if w["seat_id"] and w["seat_id"] != seat_id:
            continue
        if not windows_overlap(w["slot"], freed_slot):
            continue
        # 当天的候补：如果签到截止时间已经过了，分给他也来不及，跳过
        if day == date.today().isoformat():
            _, we = checkin_window(w["slot"])
            if datetime.now() > we:
                continue
        if credit_status(db, w["user_id"])["restricted"]:
            continue
        # 这个座位在候补同学要的整个时间段内必须没有其他有效预约
        others = db.execute(
            "SELECT slot FROM reservations WHERE seat_id = ? AND date = ? AND status = 'booked'",
            (seat_id, day),
        ).fetchall()
        if any(windows_overlap(o["slot"], w["slot"]) for o in others):
            continue
        # 候补同学自己不能已有重叠预约，也不能超过每天上限
        my_rows = db.execute(
            "SELECT slot FROM reservations WHERE user_id = ? AND date = ? AND status = 'booked'",
            (w["user_id"], day),
        ).fetchall()
        if any(windows_overlap(r["slot"], w["slot"]) for r in my_rows):
            continue
        cnt = db.execute(
            "SELECT COUNT(*) FROM reservations WHERE user_id = ? AND date = ? AND status = 'booked'",
            (w["user_id"], day),
        ).fetchone()[0]
        if cnt >= DAILY_LIMIT:
            continue
        cur = db.execute(
            "INSERT INTO reservations (user_id, seat_id, date, slot, status, created_at) VALUES (?, ?, ?, ?, 'booked', ?)",
            (w["user_id"], seat_id, day, w["slot"], datetime.now().isoformat(timespec="seconds")),
        )
        db.execute("UPDATE waitlist SET status = 'fulfilled' WHERE id = ?", (w["id"],))
        notify(
            db,
            w["user_id"],
            f"候补成功：{seat['seat_no']} 在 {day} {w['slot']} 有人释放，系统已自动为你预约，请按时签到。",
            link=f"/my#res-{cur.lastrowid}",
        )
        db.commit()
        return w["user_id"]
    return None


@app.before_request
def _auto_release():
    """每次请求进来先检查一遍有没有超时未签到的预约（不用另外配定时任务，新手好理解）"""
    release_expired_reservations(get_db())


@app.context_processor
def inject_globals():
    """模板里到处要用的变量：未读消息数、当前页面（用于导航高亮）"""
    unread = 0
    if session.get("user_id"):
        unread = get_db().execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (session["user_id"],),
        ).fetchone()[0]
    return {"unread_notifications": unread, "csrf_token": csrf_token}


# ---------------------------------------------------------------- 登录相关
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            flash("需要管理员账号才能访问")
            return redirect(url_for("seats"))
        return view(*args, **kwargs)

    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        student_id = request.form.get("student_id", "").strip()
        name = request.form.get("name", "").strip()
        password = request.form.get("password", "")

        if not student_id or not password:
            flash("学号和密码都要填")
            return redirect(url_for("login"))

        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE student_id = ?", (student_id,)
        ).fetchone()

        if user is None:
            # 学号不存在 → 当作首次注册
            if not name:
                flash("第一次使用需要填写姓名完成注册")
                return redirect(url_for("login"))
            cur = db.execute(
                "INSERT INTO users (student_id, name, password) VALUES (?, ?, ?)",
                (student_id, name, hash_password(password)),
            )
            db.commit()
            user = db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            flash(f"注册成功，欢迎你，{user['name']}")
        else:
            if not verify_password(password, user["password"]):
                flash("密码不正确")
                return redirect(url_for("login"))
            # 老版本的无盐哈希：登录成功后顺手升级为加盐哈希
            if "$" not in user["password"]:
                db.execute(
                    "UPDATE users SET password = ? WHERE id = ?",
                    (hash_password(password), user["id"]),
                )
                db.commit()

        session.clear()
        session["_csrf"] = secrets.token_urlsafe(24)
        session["user_id"] = user["id"]
        session["student_id"] = user["student_id"]
        session["name"] = user["name"]
        session["is_admin"] = bool(user["is_admin"])
        return redirect(url_for("seats"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------- 选座与预约
@app.route("/")
def index():
    return redirect(url_for("seats") if session.get("user_id") else url_for("login"))


@app.route("/seats")
@login_required
def seats():
    db = get_db()
    today = date.today().isoformat()
    day = request.args.get("date") or today

    # 选定的时间窗口：优先用 start/end 参数，同时兼容老的 slot=HH:MM-HH:MM 参数
    raw_slot = request.args.get("slot")
    if raw_slot and "-" in raw_slot:
        start, end = raw_slot.split("-", 1)
    else:
        d_start, d_end = default_window(day)
        start = request.args.get("start") or d_start
        end = request.args.get("end") or d_end
    start, end = normalize_window(start, end)
    slot = f"{start}-{end}"

    zones = db.execute("SELECT * FROM zones ORDER BY id").fetchall()
    if not zones:
        return "暂无区域数据"

    zone_id = request.args.get("zone", type=int) or zones[0]["id"]
    zone = db.execute("SELECT * FROM zones WHERE id = ?", (zone_id,)).fetchone()
    if zone is None:
        zone = zones[0]
        zone_id = zone["id"]

    # 该时段所有已被预约的座位：{seat_id: 预约人 user_id}
    day_bookings = {}
    for row in db.execute(
        "SELECT seat_id, user_id, slot FROM reservations WHERE date = ? AND status = 'booked'",
        (day,),
    ):
        day_bookings.setdefault(row["seat_id"], []).append((row["slot"], row["user_id"]))

    # 弹窗里要显示「该座位当天已被占用的时段」，所以把可预约日期（今天和明天）的占用情况都带给前端
    seat_busy = {}
    for offset in range(0, MAX_ADVANCE_DAYS + 1):
        d = (date.today() + timedelta(days=offset)).isoformat()
        day_map = {}
        for row in db.execute(
            "SELECT seat_id, user_id, slot FROM reservations WHERE date = ? AND status = 'booked'",
            (d,),
        ):
            day_map.setdefault(str(row["seat_id"]), []).append(
                [row["slot"], row["user_id"] == session["user_id"]]
            )
        seat_busy[d] = day_map

    # 从「确认预约」成功后跳回来时带上的座位 id，用于高亮和成功提示
    reserved_id = request.args.get("reserved", type=int)

    total_min = CLOSE_MIN - OPEN_MIN

    def make_segments(bookings):
        """把预约时段换算成时间条上的位置（百分比）：left 从几点开始，width 持续多久"""
        segs = []
        for s_slot, u_id in bookings:
            try:
                a, b = s_slot.split("-")
                left = (parse_hm(a) - OPEN_MIN) * 100 / total_min
                width = (parse_hm(b) - parse_hm(a)) * 100 / total_min
            except ValueError:
                continue
            segs.append({
                "left": round(max(left, 0), 2),
                "width": round(max(min(width, 100 - max(left, 0)), 1.5), 2),
                "kind": "mine" if u_id == session["user_id"] else "taken",
            })
        return segs

    seat_list = db.execute(
        "SELECT * FROM seats WHERE zone_id = ? ORDER BY id", (zone_id,)
    ).fetchall()

    seats_with_state = []
    for seat in seat_list:
        bookings = day_bookings.get(seat["id"], [])
        # 只要已有预约和所选窗口有重叠，就算被占用（例如已约 16:00-18:00，再选 17:00-19:00 也会冲突）
        busy = [(b_slot, b_uid) for b_slot, b_uid in bookings if windows_overlap(b_slot, slot)]
        busy_text = "、".join(b_slot for b_slot, _ in busy)
        if seat["status"] == "maintenance":
            state = "maintenance"
            title = f"{seat['seat_no']} 维修中，暂不可预约"
        elif busy:
            state = "mine" if any(b_uid == session["user_id"] for _, b_uid in busy) else "taken"
            title = f"{seat['seat_no']} {'我已预约' if state == 'mine' else '已被预约'}：{busy_text}"
        else:
            state = "free"
            title = f"点击 {seat['seat_no']} 选择时间段并预约"
        seats_with_state.append({
            "seat": seat,
            "state": state,
            "segments": make_segments(bookings),
            "title": title,
            "busy_text": busy_text,
            "just_booked": seat["id"] == reserved_id,
        })

    # 按排分组，页面上每排一行、左侧显示排号
    seat_rows = []
    for item in seats_with_state:
        letter = item["seat"]["seat_no"][0]
        if not seat_rows or seat_rows[-1]["letter"] != letter:
            seat_rows.append({"letter": letter, "seats": []})
        seat_rows[-1]["seats"].append(item)

    free_count = sum(1 for item in seats_with_state if item["state"] == "free")

    # 智能推荐：优先推荐「该同学在这个区域历史最常坐的那一排」里的第一个空闲座位
    recommendation = None
    rec_reason = ""
    free_seats = [item["seat"] for item in seats_with_state if item["state"] == "free"]
    if free_seats:
        fav_row = db.execute(
            """SELECT substr(s.seat_no, 1, 1) AS row_no, COUNT(*) AS cnt
               FROM reservations r JOIN seats s ON s.id = r.seat_id
               WHERE r.user_id = ? AND s.zone_id = ? AND r.status IN ('booked', 'expired')
               GROUP BY row_no ORDER BY cnt DESC LIMIT 1""",
            (session["user_id"], zone_id),
        ).fetchone()
        if fav_row is not None:
            same_row = [s for s in free_seats if s["seat_no"].startswith(fav_row["row_no"])]
            recommendation = (same_row or free_seats)[0]
            rec_reason = f"按你的历史记录，优先挑了 {fav_row['row_no']} 排的空位"
        else:
            recommendation = free_seats[0]
            rec_reason = "这是当前区域第一个空闲座位"

    # 候补：当前区域该时段约满时可以登记候补，有人取消时按登记顺序自动分配
    waiting_rows = db.execute(
        """SELECT w.*, s.seat_no FROM waitlist w LEFT JOIN seats s ON s.id = w.seat_id
           WHERE w.zone_id = ? AND w.date = ? AND w.status = 'waiting' ORDER BY w.id""",
        (zone_id, day),
    ).fetchall()
    wait_rank = [w for w in waiting_rows if windows_overlap(w["slot"], slot)]
    my_wait = None
    for idx, w in enumerate(wait_rank, 1):
        if w["user_id"] == session["user_id"]:
            my_wait = {
                "id": w["id"], "position": idx, "slot": w["slot"],
                "total": len(wait_rank), "seat_no": w["seat_no"],
            }

    # 当前区域在所选时段已被占用的座位：可以登记「指定座位候补」
    taken_seats = [
        {"id": item["seat"]["id"], "seat_no": item["seat"]["seat_no"], "busy_text": item["busy_text"]}
        for item in seats_with_state if item["state"] == "taken"
    ]

    # 预约成功后的高亮座位与快捷提示
    reserved_seat = None
    if reserved_id:
        reserved_seat = next(
            (item for item in seats_with_state if item["seat"]["id"] == reserved_id), None
        )

    # 公告栏：置顶优先，其余按最新；最多显示 3 条在选座页顶部
    announcements = db.execute(
        "SELECT * FROM announcements ORDER BY pinned DESC, id DESC LIMIT 3"
    ).fetchall()

    return render_template(
        "seats.html",
        zones=zones,
        zone_id=zone_id,
        zone_name=f"{zone['name']}（{zone['building']}）",
        day=day,
        today=today,
        max_day=(date.today() + timedelta(days=MAX_ADVANCE_DAYS)).isoformat(),
        start=start,
        end=end,
        slot=slot,
        start_options=START_OPTIONS,
        end_options=END_OPTIONS,
        seat_rows=seat_rows,
        seats_count=len(seats_with_state),
        free_count=free_count,
        recommendation=recommendation,
        rec_reason=rec_reason,
        announcements=announcements,
        wait_count=len(wait_rank),
        my_wait=my_wait,
        taken_seats=taken_seats,
        seat_busy=seat_busy,
        reserved_seat=reserved_seat,
        reserved_slot=slot,
        updated_at=datetime.now().strftime("%H:%M:%S"),
        credit=credit_status(db, session["user_id"]),
    )


@app.route("/free")
@login_required
def free_overview():
    """空座速查：一眼看清各区域在某个日期、某个时段的剩余空位"""
    db = get_db()
    today = date.today().isoformat()
    day = request.args.get("date") or today

    # 选定的时间窗口：优先用 start/end 参数，同时兼容老的 slot=HH:MM-HH:MM 参数
    raw_slot = request.args.get("slot")
    if raw_slot and "-" in raw_slot:
        start, end = raw_slot.split("-", 1)
    else:
        d_start, d_end = default_window(day)
        start = request.args.get("start") or d_start
        end = request.args.get("end") or d_end
    start, end = normalize_window(start, end)
    slot = f"{start}-{end}"

    zone_rows = db.execute(
        """SELECT z.id, z.name, z.building,
                  (SELECT COUNT(*) FROM seats s WHERE s.zone_id = z.id) AS seat_count,
                  (SELECT COUNT(*) FROM seats s WHERE s.zone_id = z.id AND s.status = 'maintenance') AS maintenance_count
           FROM zones z ORDER BY z.id"""
    ).fetchall()
    # 统计每个区域在这个时间窗口内已被占用的座位数（时段有重叠就算占用）
    booked = {}
    for row in db.execute(
        """SELECT s.zone_id, r.slot
           FROM reservations r JOIN seats s ON s.id = r.seat_id
           WHERE r.date = ? AND r.status = 'booked'""",
        (day,),
    ):
        if windows_overlap(row["slot"], slot):
            booked[row["zone_id"]] = booked.get(row["zone_id"], 0) + 1
    zones = []
    for z in zone_rows:
        usable = z["seat_count"] - z["maintenance_count"]
        used = booked.get(z["id"], 0)
        zones.append(
            {
                "id": z["id"],
                "name": z["name"],
                "building": z["building"],
                "seat_count": z["seat_count"],
                "maintenance_count": z["maintenance_count"],
                "used": used,
                "free": max(usable - used, 0),
                "percent": round(used * 100 / usable) if usable else 0,
            }
        )

    return render_template(
        "free.html",
        zones=zones,
        day=day,
        today=today,
        max_day=(date.today() + timedelta(days=MAX_ADVANCE_DAYS)).isoformat(),
        start=start,
        end=end,
        slot=slot,
        start_options=START_OPTIONS,
        end_options=END_OPTIONS,
        total_free=sum(z["free"] for z in zones),
    )


@app.route("/reserve", methods=["POST"])
@login_required
def reserve():
    db = get_db()
    seat_id = request.form.get("seat_id", type=int)
    day = request.form.get("date", "")
    slot = request.form.get("slot", "")

    # 1. 校验参数
    try:
        day_obj = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        flash("日期格式不正确")
        return redirect(url_for("seats"))
    if day_obj < date.today():
        flash("不能预约过去的日期")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot))
    if day_obj > date.today() + timedelta(days=MAX_ADVANCE_DAYS):
        flash(f"最多只能提前 {MAX_ADVANCE_DAYS} 天预约")
        return redirect(url_for("seats", date=date.today().isoformat(), slot=slot))

    # 1.0 校验时间窗口：格式为 "HH:MM-HH:MM"，在开放时间内，结束晚于开始，按 30 分钟一档
    slot, slot_err = validate_slot(slot)
    if slot_err:
        flash(slot_err)
        return redirect(url_for("seats", date=day_obj.isoformat()))

    # 1.05 信用惩罚：近 7 天超时未签到被自动释放满 3 次，暂停预约 7 天
    credit = credit_status(db, session["user_id"])
    if credit["restricted"]:
        flash(
            f"你近 {CREDIT_WINDOW_DAYS} 天内有 {credit['expired_7d']} 次超时未签到，"
            f"预约权限暂停至 {credit['banned_until']}，到期自动恢复"
        )
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot))

    # 1.1 当天的时段如果已经开始，就不能再约了（避免约到马上要被自动释放的时段）
    if day_obj == date.today() and datetime.now().time() >= slot_start(slot):
        flash("这个时段已经开始，请选择还没开始的时间")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot))

    seat = db.execute("SELECT * FROM seats WHERE id = ?", (seat_id,)).fetchone()
    if seat is None:
        flash("座位不存在")
        return redirect(url_for("seats"))
    if seat["status"] == "maintenance":
        flash("该座位正在维修，暂不可预约")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=seat["zone_id"]))

    # 2. 核心业务规则：同一座位、同一天，时间有重叠的预约只能有一条
    same_seat = db.execute(
        """SELECT r.*, u.name AS user_name FROM reservations r
           JOIN users u ON u.id = r.user_id
           WHERE r.seat_id = ? AND r.date = ? AND r.status = 'booked'""",
        (seat_id, day_obj.isoformat()),
    ).fetchall()
    conflict = next((row for row in same_seat if windows_overlap(row["slot"], slot)), None)
    if conflict is not None:
        who = "你自己" if conflict["user_id"] == session["user_id"] else conflict["user_name"]
        flash(f"{seat['seat_no']} 在 {conflict['slot']} 已被{who}预约，和你选的 {slot} 时间重叠，换一个座位或时间吧")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=seat["zone_id"]))

    # 2.1 同一个人同一时间只能约一个座位（防占座）：自己当天已有的预约只要和所选时间有重叠就不行
    my_rows = db.execute(
        "SELECT slot FROM reservations WHERE user_id = ? AND date = ? AND status = 'booked'",
        (session["user_id"], day_obj.isoformat()),
    ).fetchall()
    if any(windows_overlap(row["slot"], slot) for row in my_rows):
        flash("你在该时间已经有预约了，先取消再约其他座位")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=seat["zone_id"]))

    # 2.2 同一个人同一天最多 3 条有效预约
    count = db.execute(
        "SELECT COUNT(*) FROM reservations WHERE user_id = ? AND date = ? AND status = 'booked'",
        (session["user_id"], day_obj.isoformat()),
    ).fetchone()[0]
    if count >= DAILY_LIMIT:
        flash(f"同一天最多预约 {DAILY_LIMIT} 个时段，明天再来吧")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=seat["zone_id"]))

    # 3. 写入预约记录 + 站内消息；自己在这个时段登记的候补同时作废
    cur = db.execute(
        "INSERT INTO reservations (user_id, seat_id, date, slot, status, created_at) VALUES (?, ?, ?, ?, 'booked', ?)",
        (session["user_id"], seat_id, day_obj.isoformat(), slot, datetime.now().isoformat(timespec="seconds")),
    )
    notify(
        db,
        session["user_id"],
        f"预约成功：{seat['seat_no']} · {day_obj.isoformat()} · {slot}，"
        f"请在开始前 {CHECKIN_EARLY_MIN} 分钟至开始后 {CHECKIN_GRACE_MIN} 分钟内签到。",
        link=f"/my#res-{cur.lastrowid}",
    )
    for w in db.execute(
        "SELECT id, slot FROM waitlist WHERE user_id = ? AND date = ? AND status = 'waiting'",
        (session["user_id"], day_obj.isoformat()),
    ).fetchall():
        if windows_overlap(w["slot"], slot):
            db.execute("UPDATE waitlist SET status = 'cancelled' WHERE id = ?", (w["id"],))
    db.commit()
    flash(f"预约成功：{seat['seat_no']} · {day_obj.isoformat()} · {slot}", "success")
    return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=seat["zone_id"], reserved=seat_id))


@app.route("/my")
@login_required
def my_reservations():
    db = get_db()
    today = date.today().isoformat()
    now = datetime.now()
    rows = []
    for r in db.execute(
        """SELECT r.*, s.seat_no, z.name AS zone_name, z.building
           FROM reservations r
           JOIN seats s ON s.id = r.seat_id
           JOIN zones z ON z.id = s.zone_id
           WHERE r.user_id = ?
           ORDER BY r.date DESC, r.slot, r.id DESC""",
        (session["user_id"],),
    ).fetchall():
        item = dict(r)
        item["can_checkin"] = False
        item["checkin_hint"] = ""
        item["checkin_code"] = ""
        if r["status"] == "booked" and r["date"] >= today:
            if r["date"] == today:
                item["checkin_code"] = checkin_code(r["id"], r["date"])
            if r["date"] == today and not r["checked_in"]:
                ws, we = checkin_window(r["slot"])
                if ws <= now <= we:
                    item["can_checkin"] = True
                elif now < ws:
                    item["checkin_hint"] = f"开始前 {CHECKIN_EARLY_MIN} 分钟开放签到"
        rows.append(item)
    upcoming = sorted(
        [r for r in rows if r["status"] == "booked" and r["date"] >= today],
        key=lambda r: (r["date"], r["slot"]),
    )
    history = [r for r in rows if not (r["status"] == "booked" and r["date"] >= today)]
    my_waitlist = db.execute(
        """SELECT w.*, z.name AS zone_name, z.building, s.seat_no
           FROM waitlist w
           JOIN zones z ON z.id = w.zone_id
           LEFT JOIN seats s ON s.id = w.seat_id
           WHERE w.user_id = ? ORDER BY w.id DESC LIMIT 20""",
        (session["user_id"],),
    ).fetchall()
    return render_template(
        "my.html",
        upcoming=upcoming,
        history=history,
        today=today,
        my_waitlist=my_waitlist,
        credit=credit_status(db, session["user_id"]),
    )


@app.route("/cancel", methods=["POST"])
@login_required
def cancel():
    reservation_id = request.form.get("id", type=int)
    db = get_db()
    row = db.execute("SELECT * FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
    if row is None or row["user_id"] != session["user_id"]:
        flash("预约记录不存在")
    elif row["status"] != "booked":
        flash("这条预约已失效（已取消或已自动释放）")
    else:
        db.execute("UPDATE reservations SET status = 'cancelled' WHERE id = ?", (reservation_id,))
        db.commit()
        # 座位释放后，按候补登记顺序自动分给等待的同学
        got = fulfill_waitlist(db, row["seat_id"], row["date"], row["slot"])
        if got:
            flash("已取消预约，座位已按候补顺序自动分配给等待的同学", "success")
        else:
            flash("已取消预约，座位释放给其他同学", "success")
    return redirect(url_for("my_reservations"))


def checkin_window(slot):
    """签到时间窗：时段开始前 CHECKIN_EARLY_MIN 分钟 ~ 开始后 CHECKIN_GRACE_MIN 分钟"""
    start = datetime.combine(date.today(), slot_start(slot))
    return (
        start - timedelta(minutes=CHECKIN_EARLY_MIN),
        start + timedelta(minutes=CHECKIN_GRACE_MIN),
    )


@app.route("/checkin", methods=["POST"])
@login_required
def checkin():
    """到座签到：签到后系统就不再把它当成超时未签到自动释放"""
    reservation_id = request.form.get("id", type=int)
    db = get_db()
    row = db.execute("SELECT * FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
    if row is None or row["user_id"] != session["user_id"]:
        flash("预约记录不存在")
    elif row["status"] != "booked":
        flash("这条预约已失效，无法签到")
    elif row["date"] != date.today().isoformat():
        flash("只能对当天的预约签到")
    elif row["checked_in"]:
        flash("已经签到过了")
    else:
        ws, we = checkin_window(row["slot"])
        now = datetime.now()
        if now < ws:
            flash(f"还没到签到时间，开始前 {CHECKIN_EARLY_MIN} 分钟才能签到")
        elif now > we:
            flash("已超过签到截止时间，座位会自动释放")
        else:
            db.execute("UPDATE reservations SET checked_in = 1 WHERE id = ?", (reservation_id,))
            db.commit()
            flash("签到成功，请对号入座")
    return redirect(url_for("my_reservations"))


# ---------------------------------------------------------------- 候补、消息与个人中心
@app.route("/waitlist/add", methods=["POST"])
@login_required
def waitlist_add():
    """登记候补：当前区域该时段约满时排队，有人取消就按顺序自动分配；
    也可以指定某一个座位候补（seat_id），只等这个座位空出来"""
    db = get_db()
    zone_id = request.form.get("zone_id", type=int)
    seat_id = request.form.get("seat_id", type=int)
    day = request.form.get("date", "")
    slot = request.form.get("slot", "")
    try:
        day_obj = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        flash("日期格式不正确")
        return redirect(url_for("seats"))
    if day_obj < date.today() or day_obj > date.today() + timedelta(days=MAX_ADVANCE_DAYS):
        flash(f"只能候补今天和未来 {MAX_ADVANCE_DAYS} 天内的时段")
        return redirect(url_for("seats", date=date.today().isoformat()))
    slot, slot_err = validate_slot(slot)
    if slot_err:
        flash(slot_err)
        return redirect(url_for("seats", date=day_obj.isoformat()))

    target_seat = None
    if seat_id:
        target_seat = db.execute("SELECT * FROM seats WHERE id = ?", (seat_id,)).fetchone()
        if target_seat is None:
            flash("座位不存在")
            return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot))
        zone_id = target_seat["zone_id"]
        if target_seat["status"] == "maintenance":
            flash("该座位正在维修，暂不可候补")
            return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))
        # 如果这个座位在所选时段其实空着，直接预约就行，不用排队
        busy = db.execute(
            "SELECT slot FROM reservations WHERE seat_id = ? AND date = ? AND status = 'booked'",
            (seat_id, day_obj.isoformat()),
        ).fetchall()
        if not any(windows_overlap(b["slot"], slot) for b in busy):
            flash(f"{target_seat['seat_no']} 在当前时段是空闲的，直接点击座位预约即可")
            return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))

    zone = db.execute("SELECT * FROM zones WHERE id = ?", (zone_id,)).fetchone()
    if zone is None:
        flash("区域不存在")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot))
    credit = credit_status(db, session["user_id"])
    if credit["restricted"]:
        flash(
            f"你近 {CREDIT_WINDOW_DAYS} 天内有 {credit['expired_7d']} 次超时未签到，"
            f"预约权限暂停至 {credit['banned_until']}，暂时不能登记候补"
        )
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))
    booked_mine = db.execute(
        "SELECT slot FROM reservations WHERE user_id = ? AND date = ? AND status = 'booked'",
        (session["user_id"], day_obj.isoformat()),
    ).fetchall()
    if any(windows_overlap(b["slot"], slot) for b in booked_mine):
        flash("你在该时间已经有预约了，不需要再登记候补")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))
    mine = db.execute(
        "SELECT slot FROM waitlist WHERE user_id = ? AND date = ? AND status = 'waiting'",
        (session["user_id"], day_obj.isoformat()),
    ).fetchall()
    if any(windows_overlap(w["slot"], slot) for w in mine):
        flash("你已经候补了这个时段，不用重复登记")
        return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))
    db.execute(
        "INSERT INTO waitlist (user_id, zone_id, seat_id, date, slot, status, created_at) VALUES (?, ?, ?, ?, ?, 'waiting', ?)",
        (session["user_id"], zone_id, seat_id, day_obj.isoformat(), slot, datetime.now().isoformat(timespec="seconds")),
    )
    db.commit()
    target = f"指定座位 {target_seat['seat_no']}" if target_seat else zone["name"]
    flash(f"候补登记成功：{target} · {day_obj.isoformat()} · {slot}，有人取消时系统会按顺序自动分配并通知你", "success")
    return redirect(url_for("seats", date=day_obj.isoformat(), slot=slot, zone=zone_id))


@app.route("/waitlist/cancel", methods=["POST"])
@login_required
def waitlist_cancel():
    wid = request.form.get("id", type=int)
    db = get_db()
    row = db.execute("SELECT * FROM waitlist WHERE id = ?", (wid,)).fetchone()
    if row is None or row["user_id"] != session["user_id"]:
        flash("候补记录不存在")
    elif row["status"] != "waiting":
        flash("这条候补已经结束（已分配或已取消）")
    else:
        db.execute("UPDATE waitlist SET status = 'cancelled' WHERE id = ?", (wid,))
        db.commit()
        flash("已取消候补", "success")
    return redirect(url_for("my_reservations"))


@app.route("/notifications")
@login_required
def notifications():
    """消息列表：每页 20 条，按时间倒序"""
    db = get_db()
    per_page = 20
    total = db.execute(
        "SELECT COUNT(*) FROM notifications WHERE user_id = ?", (session["user_id"],)
    ).fetchone()[0]
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(request.args.get("page", type=int) or 1, 1), pages)
    rows = db.execute(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
        (session["user_id"], per_page, (page - 1) * per_page),
    ).fetchall()
    return render_template(
        "notifications.html", rows=rows, page=page, pages=pages, total=total
    )


@app.route("/notifications/read-all", methods=["POST"])
@login_required
def notifications_read_all():
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0", (session["user_id"],))
    db.commit()
    flash("全部消息已标为已读", "success")
    return redirect(url_for("notifications"))


@app.route("/notifications/<int:nid>/read", methods=["POST"])
@login_required
def notification_read(nid):
    """单条消息标为已读；如果消息关联了预约，点内容会直接跳到对应的预约卡片"""
    db = get_db()
    row = db.execute("SELECT * FROM notifications WHERE id = ?", (nid,)).fetchone()
    if row is None or row["user_id"] != session["user_id"]:
        flash("消息不存在")
        return redirect(url_for("notifications"))
    db.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (nid,))
    db.commit()
    link = row["link"] or ""
    if not link.startswith("/") or link.startswith("//"):
        link = ""
    # 从消息正文点进来（没有 stay 参数）且有关联预约 → 跳到预约；点「标为已读」则留在消息页
    if link and not request.form.get("stay"):
        return redirect(link)
    return redirect(url_for("notifications"))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    """个人中心：基本资料、预约统计、信用记录、修改密码"""
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    if request.method == "POST":
        old_pw = request.form.get("old_password", "")
        new_pw = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")
        if not verify_password(old_pw, user["password"]):
            flash("原密码不正确")
        elif len(new_pw) < 6:
            flash("新密码至少 6 位")
        elif new_pw != confirm_pw:
            flash("两次输入的新密码不一致")
        else:
            db.execute("UPDATE users SET password = ? WHERE id = ?", (hash_password(new_pw), user["id"]))
            db.commit()
            flash("密码修改成功，下次登录请使用新密码", "success")
        return redirect(url_for("profile"))

    # 个人统计：累计有效预约、累计时长、签到率、最常约的区域和时段
    all_rows = db.execute(
        """SELECT r.status, r.checked_in, r.slot, z.name AS zone_name
           FROM reservations r JOIN seats s ON s.id = r.seat_id JOIN zones z ON z.id = s.zone_id
           WHERE r.user_id = ?""",
        (user["id"],),
    ).fetchall()
    total_minutes = 0
    zone_counter = {}
    slot_counter = {}
    checked = expired = 0
    for r in all_rows:
        if r["status"] == "cancelled":
            continue
        try:
            a, b = r["slot"].split("-")
            total_minutes += parse_hm(b) - parse_hm(a)
        except ValueError:
            pass
        zone_counter[r["zone_name"]] = zone_counter.get(r["zone_name"], 0) + 1
        slot_counter[r["slot"]] = slot_counter.get(r["slot"], 0) + 1
        if r["status"] == "expired":
            expired += 1
        elif r["status"] == "booked" and r["checked_in"]:
            checked += 1
    finished = checked + expired
    stats = {
        "total": sum(zone_counter.values()),
        "hours": round(total_minutes / 60, 1),
        "checked": checked,
        "expired": expired,
        "checkin_rate": round(checked * 100 / finished) if finished else 0,
        "fav_zone": max(zone_counter, key=zone_counter.get) if zone_counter else "暂无",
        "fav_slot": max(slot_counter, key=slot_counter.get) if slot_counter else "暂无",
    }
    return render_template(
        "profile.html", user=user, stats=stats, credit=credit_status(db, user["id"]),
    )


# ---------------------------------------------------------------- 管理后台
def _record_filters(args):
    """解析预约记录的筛选条件（学号/姓名、状态、日期），后台列表和 CSV 导出共用同一套条件"""
    q = (args.get("q") or "").strip()
    status_filter = args.get("status") or ""
    date_filter = args.get("date") or ""
    where = []
    params = []
    if q:
        where.append("(u.student_id LIKE ? OR u.name LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if status_filter in ("booked", "cancelled", "expired"):
        where.append("r.status = ?")
        params.append(status_filter)
    else:
        status_filter = ""
    try:
        if date_filter:
            datetime.strptime(date_filter, "%Y-%m-%d")
    except ValueError:
        date_filter = ""
    if date_filter:
        where.append("r.date = ?")
        params.append(date_filter)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params, q, status_filter, date_filter


@app.route("/admin")
@login_required
@admin_required
def admin():
    db = get_db()
    stats = {
        "users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "seats": db.execute("SELECT COUNT(*) FROM seats").fetchone()[0],
        "today": db.execute(
            "SELECT COUNT(*) FROM reservations WHERE date = ? AND status = 'booked'",
            (date.today().isoformat(),),
        ).fetchone()[0],
        "booked": db.execute(
            "SELECT COUNT(*) FROM reservations WHERE status = 'booked'"
        ).fetchone()[0],
    }
    total_res = db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
    expired_cnt = db.execute(
        "SELECT COUNT(*) FROM reservations WHERE status = 'expired'"
    ).fetchone()[0]
    stats["expired"] = expired_cnt
    # 超时释放率 = 超时未签到被自动释放的预约 / 全部预约记录
    stats["release_rate"] = round(expired_cnt * 100 / total_res) if total_res else 0
    seats = db.execute(
        """SELECT s.*, z.name AS zone_name,
                  (SELECT COUNT(*) FROM reservations r
                    WHERE r.seat_id = s.id AND r.status = 'booked' AND r.date >= ?) AS upcoming_count
           FROM seats s
           JOIN zones z ON z.id = s.zone_id ORDER BY s.zone_id, s.id""",
        (date.today().isoformat(),),
    ).fetchall()
    today = date.today().isoformat()

    # 预约记录：支持按学号 / 姓名、状态、日期筛选，并分页显示
    where_sql, params, q, status_filter, date_filter = _record_filters(request.args)
    page = max(request.args.get("page", type=int) or 1, 1)
    records_total = db.execute(
        "SELECT COUNT(*) FROM reservations r JOIN users u ON u.id = r.user_id" + where_sql,
        params,
    ).fetchone()[0]
    per_page = 15
    records_pages = max(1, (records_total + per_page - 1) // per_page)
    page = min(page, records_pages)
    reservations = db.execute(
        """SELECT r.*, u.student_id, u.name AS user_name, s.seat_no, z.name AS zone_name
           FROM reservations r
           JOIN users u ON u.id = r.user_id
           JOIN seats s ON s.id = r.seat_id
           JOIN zones z ON z.id = s.zone_id"""
        + where_sql
        + " ORDER BY r.id DESC LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()

    # 今日各时间窗口的预约人数（按大家实际约的时间段分组，时间早的排前面）
    slot_rows = db.execute(
        "SELECT slot, COUNT(*) AS cnt FROM reservations WHERE date = ? AND status = 'booked' GROUP BY slot ORDER BY slot",
        (today,),
    ).fetchall()
    max_slot = max((row["cnt"] for row in slot_rows), default=0) or 1
    slot_stats = [
        {"slot": row["slot"], "count": row["cnt"], "percent": round(row["cnt"] * 100 / max_slot)}
        for row in slot_rows
    ]

    # 各区域今日预约人次（按人次最多的区域做满格，便于横向比较）
    zone_rows = db.execute(
        """SELECT z.id, z.name, z.building,
                  (SELECT COUNT(*) FROM seats s WHERE s.zone_id = z.id) AS seat_count,
                  (SELECT COUNT(*) FROM reservations r JOIN seats s ON s.id = r.seat_id
                   WHERE s.zone_id = z.id AND r.date = ? AND r.status = 'booked') AS booked_today
           FROM zones z ORDER BY z.id""",
        (today,),
    ).fetchall()
    max_zone = max((z["booked_today"] for z in zone_rows), default=0) or 1
    zone_stats = [
        {
            "name": z["name"],
            "building": z["building"],
            "seat_count": z["seat_count"],
            "booked_today": z["booked_today"],
            "percent": round(z["booked_today"] * 100 / max_zone),
        }
        for z in zone_rows
    ]

    # 近 7 天每日预约量（不含已取消），用于观察使用趋势
    start_day = date.today() - timedelta(days=6)
    day_counts = {
        row["date"]: row["cnt"]
        for row in db.execute(
            """SELECT date, COUNT(*) AS cnt FROM reservations
               WHERE date >= ? AND date <= ? AND status != 'cancelled'
               GROUP BY date""",
            (start_day.isoformat(), today),
        )
    }
    trend = []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).isoformat()
        trend.append({"day": d, "label": d[5:], "count": day_counts.get(d, 0)})
    max_trend = max((t["count"] for t in trend), default=0) or 1
    for t in trend:
        t["percent"] = round(t["count"] * 100 / max_trend)

    waitlist_rows = db.execute(
        """SELECT w.*, u.student_id, u.name AS user_name, z.name AS zone_name, s.seat_no
           FROM waitlist w
           JOIN users u ON u.id = w.user_id
           JOIN zones z ON z.id = w.zone_id
           LEFT JOIN seats s ON s.id = w.seat_id
           WHERE w.status = 'waiting' ORDER BY w.id"""
    ).fetchall()

    admin_logs = db.execute(
        """SELECT l.*, u.name AS admin_name FROM admin_logs l
           LEFT JOIN users u ON u.id = l.admin_id
           ORDER BY l.id DESC LIMIT 20"""
    ).fetchall()

    # 用户列表（用于管理员重置密码）：显示每个用户的预约条数
    users = db.execute(
        """SELECT u.id, u.student_id, u.name, u.is_admin,
                  (SELECT COUNT(*) FROM reservations r WHERE r.user_id = u.id) AS res_count
           FROM users u ORDER BY u.is_admin DESC, u.id"""
    ).fetchall()

    return render_template(
        "admin.html",
        stats=stats,
        seats=seats,
        zones=zone_rows,
        reservations=reservations,
        records_total=records_total,
        records_page=page,
        records_pages=records_pages,
        q=q,
        status_filter=status_filter,
        date_filter=date_filter,
        slot_stats=slot_stats,
        zone_stats=zone_stats,
        trend=trend,
        waitlist=waitlist_rows,
        admin_logs=admin_logs,
        users=users,
        announcements=db.execute(
            "SELECT * FROM announcements ORDER BY pinned DESC, id DESC LIMIT 20"
        ).fetchall(),
    )


@app.route("/admin/announce", methods=["POST"])
@login_required
@admin_required
def admin_announce():
    content = request.form.get("content", "").strip()
    if not content:
        flash("公告内容不能为空")
    elif len(content) > 200:
        flash("公告太长啦，控制在 200 字以内")
    else:
        db = get_db()
        db.execute(
            "INSERT INTO announcements (content, created_at) VALUES (?, ?)",
            (content, datetime.now().isoformat(timespec="seconds")),
        )
        admin_log(db, f"发布公告：{content[:30]}{'…' if len(content) > 30 else ''}")
        db.commit()
        flash("公告已发布，选座页顶部可以看到")
    return redirect(url_for("admin"))


@app.route("/admin/announce/<int:announce_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_announce_delete(announce_id):
    db = get_db()
    row = db.execute("SELECT content FROM announcements WHERE id = ?", (announce_id,)).fetchone()
    db.execute("DELETE FROM announcements WHERE id = ?", (announce_id,))
    if row is not None:
        admin_log(db, f"删除公告：{row['content'][:30]}{'…' if len(row['content']) > 30 else ''}")
    db.commit()
    flash("公告已删除")
    return redirect(url_for("admin"))


@app.route("/admin/announce/<int:announce_id>/pin", methods=["POST"])
@login_required
@admin_required
def admin_announce_pin(announce_id):
    """置顶 / 取消置顶公告：置顶的公告排在选座页公告栏最前面"""
    db = get_db()
    row = db.execute("SELECT * FROM announcements WHERE id = ?", (announce_id,)).fetchone()
    if row is None:
        flash("公告不存在")
        return redirect(url_for("admin"))
    new_pinned = 0 if row["pinned"] else 1
    db.execute("UPDATE announcements SET pinned = ? WHERE id = ?", (new_pinned, announce_id))
    admin_log(db, f"{'置顶' if new_pinned else '取消置顶'}公告：{row['content'][:30]}{'…' if len(row['content']) > 30 else ''}")
    db.commit()
    flash("公告已置顶，会优先显示在选座页公告栏" if new_pinned else "已取消置顶", "success")
    return redirect(url_for("admin") + "#announce")


@app.route("/admin/user/<int:user_id>/reset-password", methods=["POST"])
@login_required
@admin_required
def admin_user_reset_password(user_id):
    """管理员把某个用户的密码重置为默认密码 123456，并发站内消息提醒本人修改"""
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        flash("用户不存在")
        return redirect(url_for("admin") + "#users")
    if user["id"] == session["user_id"]:
        flash("不能在后台重置自己的密码，请到「个人中心」修改")
        return redirect(url_for("admin") + "#users")
    default_pw = "123456"
    db.execute("UPDATE users SET password = ? WHERE id = ?", (hash_password(default_pw), user_id))
    notify(
        db,
        user_id,
        f"管理员已将你的登录密码重置为 {default_pw}，请登录后尽快到「个人中心」修改密码。",
        link="/profile",
    )
    admin_log(db, f"重置用户 {user['student_id']}（{user['name']}）的密码为默认密码")
    db.commit()
    flash(f"已将 {user['name']}（{user['student_id']}）的密码重置为 {default_pw}，并已发消息通知本人", "success")
    return redirect(url_for("admin") + "#users")


@app.route("/admin/seat-status", methods=["POST"])
@login_required
@admin_required
def admin_seat_status():
    seat_id = request.form.get("seat_id", type=int)
    db = get_db()
    seat = db.execute("SELECT * FROM seats WHERE id = ?", (seat_id,)).fetchone()
    if seat is not None:
        new_status = "normal" if seat["status"] == "maintenance" else "maintenance"
        db.execute("UPDATE seats SET status = ? WHERE id = ?", (new_status, seat_id))
        cancelled = 0
        if new_status == "maintenance":
            # 设为维修时，自动取消该座位今天及以后的有效预约，并发消息通知本人，避免同学白跑一趟
            affected = db.execute(
                "SELECT id, user_id, date, slot FROM reservations WHERE seat_id = ? AND status = 'booked' AND date >= ?",
                (seat_id, date.today().isoformat()),
            ).fetchall()
            for r in affected:
                notify(
                    db,
                    r["user_id"],
                    f"你预约的 {seat['seat_no']}（{r['date']} {r['slot']}）因座位维修已被取消，请重新选座。",
                    link="/my",
                )
            db.execute(
                "UPDATE reservations SET status = 'cancelled' WHERE seat_id = ? AND status = 'booked' AND date >= ?",
                (seat_id, date.today().isoformat()),
            )
            cancelled = len(affected)
        if new_status == "maintenance":
            admin_log(
                db,
                f"座位 {seat['seat_no']} 设为维修中"
                + (f"（自动取消 {cancelled} 条预约并通知本人）" if cancelled else ""),
            )
        else:
            admin_log(db, f"座位 {seat['seat_no']} 恢复为正常")
        db.commit()
        msg = f"{seat['seat_no']} 已改为「{'正常' if new_status == 'normal' else '维修中'}」"
        if cancelled:
            msg += f"，并自动取消了 {cancelled} 条未开始的预约（已发消息通知本人）"
        flash(msg, "success")
    return redirect(url_for("admin"))


# ---------------------------------------------------------------- 区域与座位管理
def _next_row_letter(zone_id):
    """找出该区域已有的排号字母，返回下一个可用字母（A 之后是 B …）"""
    rows = [
        row["seat_no"][0]
        for row in get_db().execute("SELECT seat_no FROM seats WHERE zone_id = ?", (zone_id,))
        if row["seat_no"] and row["seat_no"][0].isalpha()
    ]
    if not rows:
        return "A"
    last = max(rows).upper()
    return chr(ord(last) + 1) if last < "Z" else None


@app.route("/admin/zone/add", methods=["POST"])
@login_required
@admin_required
def admin_zone_add():
    name = request.form.get("name", "").strip()
    building = request.form.get("building", "").strip()
    if not name or not building:
        flash("区域名称和楼栋都要填")
        return redirect(url_for("admin"))
    if len(name) > 30 or len(building) > 30:
        flash("名称太长了，控制在 30 字以内")
        return redirect(url_for("admin"))
    db = get_db()
    if db.execute("SELECT 1 FROM zones WHERE name = ?", (name,)).fetchone():
        flash("已经有同名区域了")
        return redirect(url_for("admin"))
    cur = db.execute("INSERT INTO zones (name, building) VALUES (?, ?)", (name, building))
    zone_id = cur.lastrowid
    for r in DEFAULT_ROWS:
        for c in range(1, DEFAULT_COLS + 1):
            db.execute(
                "INSERT INTO seats (zone_id, seat_no, status) VALUES (?, ?, 'normal')",
                (zone_id, f"{r}{c}"),
            )
    admin_log(db, f"新增区域「{name}」（{building}），自动生成 {len(DEFAULT_ROWS) * DEFAULT_COLS} 个座位")
    db.commit()
    flash(f"区域「{name}」已新增，并自动生成 {len(DEFAULT_ROWS)} 排 × {DEFAULT_COLS} 列共 {len(DEFAULT_ROWS) * DEFAULT_COLS} 个座位")
    return redirect(url_for("admin"))


@app.route("/admin/zone/<int:zone_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_zone_delete(zone_id):
    db = get_db()
    zone = db.execute("SELECT * FROM zones WHERE id = ?", (zone_id,)).fetchone()
    if zone is None:
        flash("区域不存在")
        return redirect(url_for("admin"))
    if db.execute("SELECT COUNT(*) FROM zones").fetchone()[0] <= 1:
        flash("至少保留一个区域")
        return redirect(url_for("admin"))
    used = db.execute(
        """SELECT COUNT(*) FROM reservations r JOIN seats s ON s.id = r.seat_id
           WHERE s.zone_id = ?""",
        (zone_id,),
    ).fetchone()[0]
    if used:
        flash(f"区域「{zone['name']}」已有 {used} 条预约记录，为保留数据不能删除")
        return redirect(url_for("admin"))
    db.execute("DELETE FROM waitlist WHERE zone_id = ?", (zone_id,))
    db.execute("DELETE FROM seats WHERE zone_id = ?", (zone_id,))
    db.execute("DELETE FROM zones WHERE id = ?", (zone_id,))
    admin_log(db, f"删除区域「{zone['name']}」及其全部座位")
    db.commit()
    flash(f"区域「{zone['name']}」及其座位已删除", "success")
    return redirect(url_for("admin"))


@app.route("/admin/seat/add", methods=["POST"])
@login_required
@admin_required
def admin_seat_add():
    zone_id = request.form.get("zone_id", type=int)
    db = get_db()
    zone = db.execute("SELECT * FROM zones WHERE id = ?", (zone_id,)).fetchone()
    if zone is None:
        flash("区域不存在")
        return redirect(url_for("admin"))
    letter = _next_row_letter(zone_id)
    if letter is None:
        flash("该区域排数已到 Z，无法再新增")
        return redirect(url_for("admin"))
    for c in range(1, DEFAULT_COLS + 1):
        db.execute(
            "INSERT INTO seats (zone_id, seat_no, status) VALUES (?, ?, 'normal')",
            (zone_id, f"{letter}{c}"),
        )
    admin_log(db, f"为「{zone['name']}」新增 {letter} 排 {DEFAULT_COLS} 个座位")
    db.commit()
    flash(f"「{zone['name']}」已新增 {letter} 排 {DEFAULT_COLS} 个座位（{letter}1 ~ {letter}{DEFAULT_COLS}）")
    return redirect(url_for("admin"))


@app.route("/admin/seat/<int:seat_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_seat_delete(seat_id):
    db = get_db()
    seat = db.execute("SELECT * FROM seats WHERE id = ?", (seat_id,)).fetchone()
    if seat is None:
        flash("座位不存在")
        return redirect(url_for("admin"))
    used = db.execute(
        "SELECT COUNT(*) FROM reservations WHERE seat_id = ?", (seat_id,)
    ).fetchone()[0]
    if used:
        flash(f"{seat['seat_no']} 有 {used} 条预约记录，为保留数据不能删除，可以把它设为「维修中」")
        return redirect(url_for("admin"))
    db.execute("DELETE FROM seats WHERE id = ?", (seat_id,))
    admin_log(db, f"删除空座位 {seat['seat_no']}")
    db.commit()
    flash(f"座位 {seat['seat_no']} 已删除")
    return redirect(url_for("admin"))


@app.route("/admin/export.csv")
@login_required
@admin_required
def admin_export():
    """把预约记录导出为 CSV（带 BOM，Excel 直接打开不乱码）；如果带了筛选参数，就只导出筛选结果"""
    db = get_db()
    where_sql, params, q, status_filter, date_filter = _record_filters(request.args)
    rows = db.execute(
        """SELECT r.id, u.student_id, u.name AS user_name, z.name AS zone_name, s.seat_no,
                  r.date, r.slot, r.status, r.checked_in, r.created_at
           FROM reservations r
           JOIN users u ON u.id = r.user_id
           JOIN seats s ON s.id = r.seat_id
           JOIN zones z ON z.id = s.zone_id"""
        + where_sql
        + " ORDER BY r.id DESC",
        params,
    ).fetchall()
    status_text = {"booked": "已预约", "cancelled": "已取消", "expired": "超时自动释放"}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["编号", "学号", "姓名", "区域", "座位", "日期", "时间", "状态", "签到", "创建时间"])
    for r in rows:
        writer.writerow([
            r["id"], r["student_id"], r["user_name"], r["zone_name"], r["seat_no"],
            r["date"], r["slot"], status_text.get(r["status"], r["status"]),
            "已签到" if r["checked_in"] else "未签到", r["created_at"],
        ])
    data = "\ufeff" + buf.getvalue()
    # 带筛选条件时给文件名加个日期时间前缀，方便区分不同批次的导出
    filename = "reservations_filtered.csv" if (q or status_filter or date_filter) else "reservations.csv"
    return Response(
        data,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/healthz")
def healthz():
    """健康检查接口：部署后用 curl http://地址/healthz 确认服务存活"""
    return Response('{"status":"ok"}', mimetype="application/json")


# 启动时自动建表 + 写入演示数据（表已存在则什么都不做）
init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    debug = os.environ.get("FLASK_DEBUG", "1") == "1"
    # 启动 1 秒后自动用默认浏览器打开系统页面（服务器上部署时设 NO_BROWSER=1 关闭）。
    # 调试模式会自动重启一次子进程，用 WERKZEUG_RUN_MAIN 判断，避免弹出两个浏览器窗口。
    if os.environ.get("WERKZEUG_RUN_MAIN") != "true" and os.environ.get("NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    app.run(host=host, port=port, debug=debug)
