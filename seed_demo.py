"""演示数据脚本：给 study.db 填充几个演示同学和最近一周的预约记录
（方便截图：后台统计图表、智能推荐、信用提醒、消息中心等页面不会空荡荡）。

用法（在 study-room 目录下）：
    .venv/Scripts/python.exe seed_demo.py

说明：
- 只添加数据，不删除你已有的账号和预约；
- 重复运行不会重复插入（检测到演示同学已有预约记录就跳过）；
- 演示同学密码统一为 123456，管理员仍是 admin / admin123。
"""
import sqlite3
from datetime import date, datetime, timedelta

import app as appmod

DEMO_USERS = [
    ("2024001", "张三"),
    ("2024002", "李四"),
    ("2024003", "王五"),
    ("2024004", "赵六"),
    ("2024005", "陈七"),
    ("2024006", "周八"),
]
DEMO_PASSWORD = "123456"


def ensure_users(db):
    """确保演示同学存在（不存在才创建），返回 {学号: user_id}"""
    ids = {}
    for student_id, name in DEMO_USERS:
        row = db.execute("SELECT id FROM users WHERE student_id = ?", (student_id,)).fetchone()
        if row is None:
            cur = db.execute(
                "INSERT INTO users (student_id, name, password) VALUES (?, ?, ?)",
                (student_id, name, appmod.hash_password(DEMO_PASSWORD)),
            )
            ids[student_id] = cur.lastrowid
        else:
            ids[student_id] = row[0]
    return ids


def add_reservation(db, user_id, seat_id, day, slot, status="booked", checked_in=0):
    """插入一条预约记录，创建时间放在前一天"""
    created = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d") + "T10:00:00"
    db.execute(
        """INSERT INTO reservations (user_id, seat_id, date, slot, status, checked_in, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user_id, seat_id, day, slot, status, checked_in, created),
    )


def main():
    db = sqlite3.connect(appmod.DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")

    ids = ensure_users(db)
    demo_ids = list(ids.values())
    marks = ",".join("?" * len(demo_ids))
    exists = db.execute(
        f"SELECT COUNT(*) FROM reservations WHERE user_id IN ({marks})", demo_ids
    ).fetchone()[0]
    if exists:
        db.commit()
        db.close()
        print(f"演示同学已有 {exists} 条预约记录，跳过重复插入。")
        print("演示账号：2024001 ~ 2024006，密码均为 123456")
        return

    seats = [
        row["id"]
        for row in db.execute(
            "SELECT id FROM seats WHERE status = 'normal' ORDER BY zone_id, id"
        ).fetchall()
    ]
    if len(seats) < 11:
        print("正常座位不足 11 个，请先在后台把维修中的座位恢复，或删掉旧区域后重试。")
        return

    today = date.today()
    uid = lambda sid: ids[sid]  # noqa: E731

    # 1) 过去 6 天：每天 3 条已签到记录，让趋势图、时段分布图有数据；其中一天加一条已取消
    for offset in range(1, 7):
        d = (today - timedelta(days=offset)).isoformat()
        base = offset % 3
        add_reservation(db, uid("2024001"), seats[base], d, "09:00-11:00", checked_in=1)
        add_reservation(db, uid("2024002"), seats[base + 1], d, "14:00-16:00", checked_in=1)
        add_reservation(db, uid("2024003"), seats[base + 2], d, "16:00-18:00", checked_in=1)
        if offset == 2:
            add_reservation(db, uid("2024004"), seats[base + 3], d, "19:00-21:00", status="cancelled")

    # 2) 超时未签到（信用记录）：
    #    张三近 7 天 2 次 → 显示“信用提醒”；陈七 3 次 → 触发暂停预约 7 天，方便截信用惩罚效果
    for offset in (5, 4):
        d = (today - timedelta(days=offset)).isoformat()
        add_reservation(db, uid("2024001"), seats[6], d, "19:00-21:00", status="expired")
    for offset in (6, 5, 4):
        d = (today - timedelta(days=offset)).isoformat()
        add_reservation(db, uid("2024005"), seats[7], d, "19:00-21:00", status="expired")

    # 3) 今天：已签到的记录不会被系统自动释放，适合演示“已签到”状态
    add_reservation(db, uid("2024001"), seats[8], today.isoformat(), "08:00-10:00", checked_in=1)
    add_reservation(db, uid("2024002"), seats[9], today.isoformat(), "10:00-12:00", checked_in=1)

    # 4) 明天：待使用的预约（状态为“已预约”，可以演示签到/取消/取座码）
    tomorrow = (today + timedelta(days=1)).isoformat()
    add_reservation(db, uid("2024001"), seats[8], tomorrow, "09:00-11:00")
    add_reservation(db, uid("2024003"), seats[9], tomorrow, "14:00-16:00")
    add_reservation(db, uid("2024004"), seats[10], tomorrow, "16:00-18:00")

    # 5) 给张三、李四各发一条未读消息，方便演示消息中心的红点和已读功能
    now = datetime.now().isoformat(timespec="seconds")
    for who, content in [
        ("2024001", "预约成功：演示数据已为你生成，请到「我的预约」查看。"),
        ("2024002", "系统提醒：本演示账号有一条明天的预约，请按时签到。"),
    ]:
        db.execute(
            "INSERT INTO notifications (user_id, content, is_read, link, created_at) VALUES (?, ?, 0, ?, ?)",
            (uid(who), content, "/my", now),
        )

    db.commit()
    total = db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
    db.close()
    print("演示数据已写入 study.db")
    print("演示账号（密码均为 123456）：")
    for sid, name in DEMO_USERS:
        print(f"  {sid}  {name}")
    print(f"当前数据库共有 {total} 条预约记录；用 admin / admin123 登录后台即可看到统计图表。")


if __name__ == "__main__":
    main()
