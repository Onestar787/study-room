# 部署实验记录与报告素材（IaaS vs PaaS）

> 用法：按下面的表一步步做，把「实际命令 / 实际耗时 / 截图文件名 / 遇到的问题」填进空列。
> 报告正文可以直接用这里的表格和截图清单，不需要另外整理。
> 两套部署用**同一份代码**（同一个 Git 仓库、同一个 `app.py`），只改环境变量和启动方式。

## 0. 部署前统一准备（两条路线都要做）

| 步骤 | 命令 / 操作 | 说明 |
|---|---|---|
| 1 | `git init` → `git add .` → `git commit -m "first commit"` | 本地初始化仓库（已在项目里做好首次提交） |
| 2 | 在 GitHub / Gitee 新建仓库并 `git push` | PaaS 路线靠推送触发自动构建；IaaS 路线靠 `git clone` 拉代码 |
| 3 | `pip install -r requirements.txt` | 依赖只有 Flask + gunicorn（Windows 不装 gunicorn） |
| 4 | 记录本地启动命令 | 本地：`.venv/Scripts/python.exe app.py`；生产：`gunicorn -c gunicorn.conf.py app:app` |
| 5 | 记下健康检查地址 | `GET /healthz` 返回 `{"status":"ok"}` 说明进程存活 |

**生产环境要改的 4 个环境变量**（完整说明见 `.env.example`）：

| 变量 | 生产值 | 为什么 |
|---|---|---|
| `SECRET_KEY` | 32 字节随机串 | 默认值只适合本地，公开会被伪造会话 |
| `FLASK_DEBUG` | `0` | 调试器不能暴露在公网 |
| `NO_BROWSER` | `1` | 服务器上不能弹浏览器 |
| `DB_PATH` | 项目目录外的持久化路径 | 避免重新拉代码/重建容器时把数据库删掉 |

---

## 1. 路线 A：IaaS（云服务器 ECS / 轻量应用服务器）

> 思路：租一台 Linux 云主机，操作系统以上的东西全部自己装、自己配。
> 建议系统：Ubuntu 22.04 LTS；安全组放行 22（SSH）、80（HTTP）。

### 1.1 手动部署（推荐在报告里用这条，步骤区分度大）

> 偷懒办法：把代码传到服务器后，在项目目录执行 `bash deploy/setup_ecs.sh`，脚本会自动完成下面第 2–8 步（装依赖、建虚拟环境、生成 `.env`、写 systemd、配 Nginx、检查 `/healthz`）。`deploy/` 目录里也放了 `study-room.service` 和 `nginx-study-room.conf` 两个参考文件，手动配置时直接复制即可。
> 报告里建议仍然按下面的步骤写（可以把脚本当作“一键复现”的补充说明）。

| # | 步骤 | 命令（示例） | 耗时 | 截图 | 遇到的问题 |
|---|---|---|---|---|---|
| 1 | 购买并登录 ECS | `ssh root@<公网IP>` | | `iaas-01-ssh.png` | |
| 2 | 装系统依赖 | `apt update && apt install -y python3-venv python3-pip nginx git` | | `iaas-02-apt.png` | |
| 3 | 拉代码 | `git clone <仓库地址> /opt/study-room && cd /opt/study-room` | | `iaas-03-clone.png` | |
| 4 | 建虚拟环境装依赖 | `python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt` | | `iaas-04-pip.png` | |
| 5 | 准备数据目录 | `mkdir -p /var/lib/study-room && chown www-data /var/lib/study-room`（或用 root 跑） | | — | |
| 6 | 写环境变量文件 | `cp .env.example .env`，修改 `SECRET_KEY`、`DB_PATH=/var/lib/study-room/study.db` | | `iaas-05-env.png` | |
| 7 | 配置 systemd 守护进程 | 见下方 unit 文件，`systemctl daemon-reload && systemctl enable --now study-room` | | `iaas-06-systemd.png` | |
| 8 | 配置 Nginx 反向代理 | 见下方配置，`nginx -t && systemctl reload nginx` | | `iaas-07-nginx.png` | |
| 9 | 安全组放行端口 | 控制台放行 80（和 22），8000 不对公网开放 | | `iaas-08-security-group.png` | |
| 10 | 验证 | `curl http://<公网IP>/healthz`；浏览器访问 `http://<公网IP>` | | `iaas-09-healthz.png`、`iaas-10-home.png` | |
| 11 | 验证持久化 | 重启服务器 `reboot` 后再访问，账号和数据还在 | | `iaas-11-reboot.png` | |

**systemd：`/etc/systemd/system/study-room.service`**

```ini
[Unit]
Description=Study Room Reservation (Flask + Gunicorn)
After=network.target

[Service]
WorkingDirectory=/opt/study-room
EnvironmentFile=/opt/study-room/.env
ExecStart=/opt/study-room/.venv/bin/gunicorn -c gunicorn.conf.py app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

**Nginx：`/etc/nginx/sites-available/study-room`**（软链到 `sites-enabled`）

```nginx
server {
    listen 80;
    server_name _;            # 有域名就改成域名

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### 1.2 Docker 部署（IaaS 的替代方案，步骤少很多，适合在报告里做延伸对比）

| # | 步骤 | 命令 | 耗时 | 截图 |
|---|---|---|---|---|
| 1 | 安装 Docker | `curl -fsSL https://get.docker.com \| sh` | | `iaas-docker-01.png` |
| 2 | 构建镜像 | `docker build -t study-room .` | | `iaas-docker-02-build.png` |
| 3 | 启动容器 | `docker run -d --name study-room -p 8000:8000 -e SECRET_KEY=<随机串> -v study-data:/data --restart unless-stopped study-room` | | `iaas-docker-03-run.png` |
| 4 | 验证 | `docker ps`、`curl http://127.0.0.1:8000/healthz`、`docker logs --tail 20 study-room` | | `iaas-docker-04-ps.png` |

> 对比点：同样是 IaaS，手动部署有 10+ 步、要自己维护 systemd 和 Nginx；用 Docker 只要 4 步，
> 但依然要自己管服务器、安全补丁、磁盘和 Docker 引擎。

---

## 2. 路线 B：PaaS（Railway / Render 等，任选其一）

> 思路：把代码推到 Git，平台读 `requirements.txt` 自动构建镜像并运行 `Procfile` 里的启动命令；
> 端口由平台通过 `PORT` 环境变量注入，HTTPS 和域名平台自动提供。

| # | 步骤 | 操作 | 耗时 | 截图 | 遇到的问题 |
|---|---|---|---|---|---|
| 1 | 注册并新建项目 | 平台控制台 → New Project / New Web Service → 关联 Git 仓库 | | `paas-01-new.png` | |
| 2 | 配置构建与启动 | 构建命令 `pip install -r requirements.txt`；启动命令 `gunicorn -c gunicorn.conf.py app:app`（Railway 会自动识别 `Procfile`） | | `paas-02-build.png` | |
| 3 | 配置环境变量 | `SECRET_KEY=<随机串>`、`FLASK_DEBUG=0`、`NO_BROWSER=1`（`PORT` 不用填，平台自动注入） | | `paas-03-env.png` | |
| 4 | 首次部署 | 点 Deploy，观察 Build / Deploy 日志 | | `paas-04-log.png` | |
| 5 | 生成公网域名 | Settings → Domains / Generate Domain | | `paas-05-domain.png` | |
| 6 | 验证 | 访问 `https://<平台域名>/healthz` 与首页 | | `paas-06-healthz.png` | |
| 7 | 验证持久化 | 手动 Redeploy / Restart 后再访问，观察账号和数据是否还在 | | `paas-07-redeploy.png` | |

### PaaS 上的 SQLite 持久化说明（报告里一定要写的一段分析）

- PaaS 的容器文件系统默认是**临时的**：每次重新部署、重启或平台扩缩容，容器里的 `study.db` 都会被重置回镜像里的初始状态 → 注册的账号和预约记录会丢。
- 免费档一般**不提供持久化磁盘**；付费档可以挂载 Volume（把 `DB_PATH` 指到挂载目录，如 `/data/study.db`），但需要额外费用。
- 更“云原生”的做法是把 SQLite 换成平台提供的托管数据库（PostgreSQL / MySQL），需要在代码里改用对应驱动并重写 SQL 方言——**这超出了本次作业范围**，所以本次作业在 PaaS 上明确接受“演示可用、数据不持久”的限制，并在报告里把它作为 PaaS 的一个对比结论：
  - IaaS：数据放本地磁盘，持久化天然可控，但备份、迁移要自己负责；
  - PaaS：部署运维几乎为零，但状态数据要么买持久卷，要么迁到托管数据库（改造成本）。
- 可以做一个对比验证：在 PaaS 上注册一个账号 → 点 Restart → 刷新页面看账号是否还能登录，把结果截图写进报告。

---

## 3. 两套部署对比表（报告正文可直接用）

| 对比维度 | IaaS（ECS 手动部署） | IaaS（ECS + Docker） | PaaS（Railway / Render） |
|---|---|---|---|
| 需要自己做的事 | 买服务器、装环境、拉代码、systemd、Nginx、安全组 | 买服务器、装 Docker、构建运行 | 关联 Git 仓库、配环境变量 |
| 部署步骤数 | 约 10–11 步 | 约 4 步 | 约 5 步（含域名生成） |
| 首次部署耗时（实测） | ______ 分钟 | ______ 分钟 | ______ 分钟 |
| 每次更新代码 | `git pull` + `systemctl restart` | `git pull` + `docker build` + `docker run` | `git push` 自动构建部署 |
| 运维负担 | 高：系统补丁、磁盘、进程守护、Nginx 都要管 | 中：管服务器和 Docker，应用打包已标准化 | 低：平台托管运行、日志、重启 |
| 扩缩容 | 手动升配或自己加机器 | 手动；多实例还要处理 SQLite 共享问题 | 控制台滑杆/自动扩缩（注意 SQLite 不能多实例共享） |
| 数据持久化 | 本地磁盘，自己备份 | 挂载 Volume，自己备份 | 需付费 Volume 或换托管数据库；免费档重启丢数据 |
| HTTPS / 域名 | 自己配证书（Let's Encrypt）或买 | 同左 | 平台自动提供 HTTPS 域名 |
| 日志与监控 | 自己看 journalctl / 装监控 | `docker logs` / 自己装 | 平台控制台直接看日志和指标 |
| 费用 | 学生机约几十元/月（或按量） | 同左 | 有免费档 / 按用量计费 |
| 适合场景 | 想完全掌控环境、学习 Linux 运维 | 需要标准化交付、快速迁移 | 快速上线原型、不想碰服务器 |

---

## 4. 踩坑记录表（写报告时最真实、最加分的一节）

| # | 环境 | 现象 / 报错 | 原因 | 解决办法 |
|---|---|---|---|---|
| 1 | | | | |
| 2 | | | | |
| 3 | | | | |

常见可填写项（按实际情况选）：
- 安全组没放行 80 端口 → 浏览器打不开但 `curl 127.0.0.1:8000` 正常；
- 忘了设 `FLASK_DEBUG=0` / `NO_BROWSER=1` → 生产环境异常；
- `DB_PATH` 目录不存在或无写权限 → 启动时报 sqlite3 无法打开数据库；
- PaaS 重启后数据丢失 → 容器文件系统不持久；
- `gunicorn` 多 worker 并发写 SQLite 报 `database is locked` → 改成 `workers=1, threads=4` 并开启 WAL。

---

## 5. 报告截图清单（按顺序放，图注一句话说明）

**部署过程**
- [ ] 云服务器 SSH 登录成功
- [ ] 安装依赖命令执行成功
- [ ] `systemctl status study-room` 显示 active (running)
- [ ] Nginx 配置与 `nginx -t` 通过
- [ ] 安全组规则（放行 80/22）
- [ ] 浏览器访问公网 IP 打开系统首页
- [ ] `curl /healthz` 返回 `{"status":"ok"}`
- [ ] PaaS 项目配置页（构建命令、启动命令、环境变量）
- [ ] PaaS 部署日志（Build / Deploy 成功）
- [ ] PaaS 生成的 HTTPS 域名访问首页
- [ ] 重启后数据仍在 / PaaS 重启后数据丢失对照图

**系统功能**（本地或任一部署环境截图，建议用 `seed_demo.py` 生成演示数据后截）
- [ ] 登录页
- [ ] 选座页：公告、推荐、座位图与占用时间条、只看空闲
- [ ] 预约确认弹窗（显示已占时段与冲突提示）
- [ ] 我的预约：取座码、签到、候补
- [ ] 空座速查
- [ ] 消息通知（未读红点、单条已读）
- [ ] 个人中心（统计、信用提醒/信用惩罚）
- [ ] 管理后台：数据概览、趋势图、时段分布、区域人次
- [ ] 管理后台：座位/区域/公告管理、用户重置密码、预约记录筛选分页、CSV 导出、操作日志

---

## 6. 费用估算（填你实际选择的实例/套餐）

| 项目 | 路线 A：IaaS | 路线 B：PaaS |
|---|---|---|
| 规格 / 套餐 | | |
| 资费 | | |
| 本次实验周期 | | |
| 预估花费 | | |

---

## 7. 结论要点（可以直接改写进报告）

1. 同一份 Flask + SQLite 应用，在 IaaS 上需要自己完成运行环境、进程守护（systemd）、反向代理（Nginx）、安全组等一整套配置，步骤多但可控性强；在 PaaS 上只需关联仓库、配置环境变量和启动命令，平台完成构建、运行、HTTPS 与日志。
2. IaaS 的复杂度主要来自“操作系统以上都要自己配”，但数据持久化天然落地；PaaS 几乎零运维，但免费档容器文件系统不持久，SQLite 状态数据要么买持久卷、要么换托管数据库。
3. 通过环境变量（`PORT`、`SECRET_KEY`、`DB_PATH` 等）把配置与代码分离，是同一份代码能同时跑在两种模式上的关键；`/healthz` 健康检查接口让两种环境都能快速确认服务状态。
4. 综合来看：原型/课程演示优先 PaaS；需要数据可靠、可定制环境或长期运行则选 IaaS；IaaS 上再叠加 Docker 可以在“可控”和“可复现”之间取得折中。
