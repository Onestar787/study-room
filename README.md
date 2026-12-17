# 校园自习空间智能预约与空闲座位共享系统

一个最小但完整可用的 Web 应用：Flask + SQLite + HTML 模板，全部代码在一个 `app.py` 里，适合新手照着手改。

## 一、怎么跑起来（Windows）

最简单：直接双击项目文件夹里的 `start.bat`（自动启动并打开浏览器）。

或者在项目目录 `study-room/` 下打开终端（PowerShell 或 Git Bash 都行）：

```bash
# 首次（已装好 .venv 可跳过 1~3 步）
python -m venv .venv
.venv\Scripts\Activate.ps1        # Git Bash 用 source .venv/Scripts/activate
pip install -r requirements.txt

# 启动（1 秒后自动打开浏览器）
.venv/Scripts/python.exe app.py
```

- 系统地址：<http://127.0.0.1:5000>
- 第一次使用：在登录页填好学号、姓名、密码，会自动注册
- 管理员账号：`admin` / `admin123`
- 停止服务：在终端里按 `Ctrl + C`

## 二、哪些文件是干嘛的

```
study-room/
├── app.py                 后端全部逻辑（路由 + 数据库 + 业务规则）
├── requirements.txt       依赖清单（Flask + gunicorn）
├── start.bat              双击启动（Windows 本地）
├── seed_demo.py           一键写入演示数据（演示同学 + 一周预约记录，方便截图）
├── gunicorn.conf.py       生产环境 Gunicorn 配置（1 进程 4 线程 + 读取 PORT）
├── Procfile               PaaS 启动命令（Railway 等平台自动识别）
├── Dockerfile             IaaS 的 Docker 镜像构建文件（可选）
├── .env.example           环境变量示例（复制为 .env 后填写）
├── DEPLOY.md              部署实验记录模板 + 报告素材（IaaS / PaaS 对比表、截图清单）
├── deploy/
│   ├── setup_ecs.sh       IaaS 一键部署脚本（Ubuntu：装环境 + systemd + Nginx + 健康检查）
│   ├── study-room.service systemd 参考文件
│   └── nginx-study-room.conf Nginx 反向代理参考文件
├── templates/
│   ├── base.html          公共布局和样式（导航栏、卡片、座位颜色、toast 都在这里）
│   ├── login.html         登录/注册页
│   ├── seats.html         选座页：公告、区域胶囊、智能推荐、候补登记、座位图（含占用时间条）
│   ├── free.html          空座速查：各区域当前时段剩余空位
│   ├── my.html            我的预约：待使用卡片（取座码/签到/取消）、我的候补、历史记录
│   ├── notifications.html 消息通知：预约成功、候补成功、超时释放、维修取消（分页）
│   ├── profile.html       个人中心：预约统计、信用记录、修改密码
│   └── admin.html         管理后台：统计图表、区域与座位管理、公告、候补队列、预约记录、CSV 导出
└── study.db               运行后自动生成的 SQLite 数据库
```

## 三、已经实现的功能

| 模块 | 功能 |
|---|---|
| 用户 | 登录即注册（学号 + 姓名 + 密码），密码以**加盐 SHA-256** 哈希存储（老的无盐账号登录时自动升级） |
| 选座 | 3 个区域，每个区域 4 排 × 6 列共 24 个座位；按区域、日期、开始时间 / 结束时间（30 分钟一档，08:00–22:00）查看 |
| 预约 | 点击空闲座位会先弹出确认框（可调整日期、开始 / 结束时间，校验通过再点「确认预约」），不会误点直接占用；弹窗内显示**该座位当天已被占用的时段**（时间条 + 文字标签），选到重叠时间会即时提示并禁止提交，点取消后再打开会记住上次选的时间；预约成功后返回选座页会**高亮该座位**并给出「查看我的预约 / 继续选座」快捷入口；**同一座位同一天时间有重叠的预约只能有一条**（如已约 16:00-17:00，再选 16:30-18:00 会冲突），冲突会提示 |
| 页面刷新 | 选座页显示「数据更新于 HH:MM:SS」和「刷新空座」按钮，并每 30 秒自动刷新（弹窗打开时暂停），避免别人取消后页面不更新 |
| 防占座 | 同一人时间重叠的预约只能有 1 个座位；同一人一天最多 3 条有效预约；当天已开始的时间不能再约；**最多提前 1 天预约**（今天和明天） |
| 智能推荐 | 选座页顶部推荐一个空闲座位（优先选该同学在本区域历史最常坐的那一排），点推荐按钮同样先弹确认框再预约 |
| 选座图 | 按排展示、带讲台/入口方位和排号；每个座位下方有 08:00–22:00 占用时间条，灰色座位悬停可看被占用的具体时间段 |
| 候补捡漏 | ① 区域约满时可登记区域候补并显示排队名次；② 在选座页「想约的座位已被占？」处可**指定具体座位候补**，只等这一个座位空出来；有人取消时按登记顺序自动分配座位（要求座位在候补时段内整段空闲、候补人无冲突且未超上限），并发送带跳转链接的消息通知 |
| 签到与释放 | 当天预约在**开始前 15 分钟 ~ 开始后 30 分钟内**可签到；开始 30 分钟仍未签到 → 系统自动把预约置为「超时自动释放」，座位重新可约，并优先分配给候补同学 |
| 信用规则 | 近 7 天超时未签到被自动释放累计满 3 次 → 暂停预约/候补 7 天（从最近一次超时日期起算，到期自动恢复） |
| 消息通知 | 顶部「消息」带未读数红点：预约成功、候补成功、超时释放、被管理员取消（维修）都会收到站内消息，并关联到对应预约；支持**单条标为已读**、点击未读消息自动标已读并跳到「我的预约」对应卡片、一键全部已读 |
| 我的预约 | 待使用卡片（取座码/签到/取消）与历史记录分组；历史记录超过 10 条时默认显示最近 10 条，其余可展开查看 |
| 个人中心 | 学号/姓名/身份/信用状态、累计有效预约、累计时长、签到率、最常去的区域与时段、修改密码 |
| 取座码 | 当天待使用的预约卡片显示 6 位取座码，到馆凭码入座 |
| 空座速查 | 顶部导航「空座速查」：列出各区域在所选日期、时间窗口的剩余空位数，点击直达选座页 |
| 公告栏 | 管理员在后台发布/删除公告，可**置顶/取消置顶**；置顶优先、其余按最新，最多显示 3 条在选座页顶部 |
| 管理 | 数据概览（含超时释放率）、近 7 天每日预约量、今日各时间窗口预约人数、各区域今日预约人次、**新增/删除区域、给区域加一排座位、删除空座位**、座位设为维修（二次确认时提示将取消几条预约，取消后发消息通知本人）/恢复、公告管理（置顶）、**用户管理（重置密码为 123456 并发消息通知）**、候补队列（显示「指定座位 / 区域任意空位」）、**预约记录按学号·姓名 / 状态 / 日期筛选 + 分页（每页 15 条）**、**导出全部记录或当前筛选结果 CSV**、**管理员操作日志（最近 20 条）** |
| 安全与并发 | 所有 POST 表单带 **CSRF 令牌**校验；SQLite 开启 **WAL + busy_timeout**，降低并发预约时的写锁冲突；生产配置 `gunicorn.conf.py` 用 1 进程 4 线程适配 SQLite |
| 界面交互 | 提示消息以右下角 **toast** 自动消失；表单提交后按钮自动禁用防连点；弹窗支持 Esc 关闭并归还焦点；选座页可勾选**「只看空闲」**；小屏下表格可横向滚动 |
| 运维接口 | `GET /healthz` 返回 `{"status":"ok"}`，部署后用来确认服务存活 |

## 四、八张数据表（报告里的 ER 图可以直接照这个画）

- `users(id, student_id, name, password, is_admin)`
- `zones(id, name, building)`
- `seats(id, zone_id → zones.id, seat_no, status)`  status 为 `normal` / `maintenance`
- `reservations(id, user_id → users.id, seat_id → seats.id, date, slot, status, checked_in, created_at)`  status 为 `booked` / `cancelled` / `expired`
- `announcements(id, content, pinned, created_at)`  `pinned` 为 1 表示置顶
- `waitlist(id, user_id → users.id, zone_id → zones.id, seat_id → seats.id 可空, date, slot, status, created_at)`  `seat_id` 为空表示候补区域内任意空位，有值表示指定座位候补；status 为 `waiting` / `fulfilled` / `cancelled`
- `notifications(id, user_id → users.id, content, is_read, link, created_at)`  `link` 为关联的站内地址（如 `/my#res-12`）
- `admin_logs(id, admin_id → users.id, action, created_at)`  管理员操作日志

## 五、改代码的练习顺序（建议按这个顺序熟悉）

1. 改顶部的 `OPEN_TIME` / `CLOSE_TIME` / `STEP_MINUTES`（比如改成 07:00-23:00，或 60 分钟一档），保存后看页面变化
2. 改 `init_db()` 里的区域名和座位排数（把 6 列改成 8 列），删掉 `study.db` 后重启
3. 在 `reserve()` 里把「同一天最多 3 条」改成 2 条
4. 在 `release_expired_reservations()` 里把「开始 30 分钟未签到自动释放」改成 15 分钟
5. 改 `seats()` 里的推荐规则：比如优先推荐 B 排（而不是历史常坐排）

## 六、部署相关的配置（都走环境变量，本地不设也能跑）

| 环境变量 | 作用 | 本地默认 |
|---|---|---|
| `SECRET_KEY` | 会话签名密钥，部署时改成随机字符串 | `dev-secret-key-please-change` |
| `PORT` | 监听端口（PaaS 平台会自动注入） | `5000` |
| `HOST` | 监听地址，服务器上设为 `0.0.0.0` | `127.0.0.1` |
| `FLASK_DEBUG` | 是否调试模式，生产环境设为 `0` | `1` |
| `DB_PATH` | SQLite 数据库文件路径 | 项目目录下 `study.db` |
| `NO_BROWSER` | 设为 `1` 时启动不自动弹浏览器（服务器上用） | 不设（自动打开） |

生产环境不要用 `app.run()`：Linux 上用 `gunicorn -c gunicorn.conf.py app:app`（`requirements.txt` 已含 gunicorn；配置里已设好 0.0.0.0 监听 `$PORT`、1 进程 4 线程），前面挂 Nginx。启动后访问 `/healthz` 应返回 `{"status":"ok"}`。

PaaS 平台会自动读取根目录的 `Procfile`（`web: gunicorn -c gunicorn.conf.py app:app`）；IaaS 想用 Docker 的话直接 `docker build -t study-room .` 再按 `Dockerfile` 顶部注释运行即可。环境变量模板见 `.env.example`。

## 七、主要业务参数（`app.py` 顶部，改数字即可）

`MAX_ADVANCE_DAYS = 1`（最多提前 1 天）、`DAILY_LIMIT = 3`（每天最多 3 条）、`CHECKIN_EARLY_MIN = 15`（开始前 15 分钟可签到）、`CHECKIN_GRACE_MIN = 30`（开始后 30 分钟未签到自动释放）、`CREDIT_WINDOW_DAYS = 7` / `CREDIT_LIMIT = 3` / `CREDIT_BAN_DAYS = 7`（近 7 天超时释放满 3 次暂停预约 7 天）、`OPEN_TIME / CLOSE_TIME / STEP_MINUTES`（开放时间与时间粒度）。

## 八、与部署对比作业的对应关系

- **IaaS 路线**（云服务器 ECS/轻量）：自己装 Python、Nginx、拉代码、配 systemd、配安全组 → 步骤多、要维护
- **PaaS 路线**（如 Railway / Render / 腾讯云 CloudBase）：代码推到 Git，平台检测 `requirements.txt` 自动构建；数据库可直接用本地 SQLite 文件（注意平台磁盘持久化问题，可换托管 PostgreSQL/MySQL 并在报告里说明成本）

两套用同一份代码、同一个 `app.py`，正好满足「同一应用、两种部署模式对比」的要求。

完整的部署步骤、对比表、踩坑记录、截图清单和结论要点见 **[`DEPLOY.md`](DEPLOY.md)**（照着做、照着填就能当报告素材）。

## 九、安全与并发加固说明（报告里可以写的一节）

- **CSRF 防护**：`app.py` 里 `csrf_token()` 为每个会话生成随机令牌，所有 POST 表单都带隐藏字段 `_csrf`，`_csrf_protect()` 在请求进入时用 `hmac.compare_digest` 校验；令牌缺失或不匹配时拒绝执行并提示「页面已过期，请刷新后重试」。
- **密码安全**：加盐 SHA-256 哈希存储，校验用 `hmac.compare_digest` 防时序攻击；登录后重新生成会话与 CSRF 令牌（防会话固定）。
- **SQLite 并发**：连接设置 `busy_timeout=5000`，初始化时开启 `WAL` 日志模式（读写可并行，写锁冲突时排队而不是直接报错）；配合 `gunicorn.conf.py` 的 `workers=1, threads=4`，在单机 SQLite 下避免多进程写锁竞争。
- **运维健壮性**：配置全部走环境变量（`SECRET_KEY`、`FLASK_DEBUG`、`DB_PATH` 等），代码与配置分离，同一份代码可分别跑在本地、IaaS、PaaS。

## 十、演示数据脚本（截图前跑一次，页面不空）

```bash
.venv/Scripts/python.exe seed_demo.py
```

- 创建 6 个演示同学：`2024001 张三`、`2024002 李四`、`2024003 王五`、`2024004 赵六`、`2024005 陈七`、`2024006 周八`，密码统一为 `123456`
- 写入过去 6 天的已签到/已取消记录、2–3 条超时释放记录（张三显示「信用提醒」，陈七触发「暂停预约」）、今天已签到记录和明天的待使用预约，并给两位同学发未读消息
- 只添加数据，不删除已有账号和预约；重复运行会自动跳过，不会重复插入
