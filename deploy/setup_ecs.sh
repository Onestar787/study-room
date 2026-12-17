#!/usr/bin/env bash
# 一键部署脚本（Ubuntu 22.04，腾讯云轻量 / 阿里云 ECS 通用）
#
# 用法：把项目传到服务器（git clone 或 scp）后，在项目目录执行：
#   bash deploy/setup_ecs.sh
#
# 脚本会依次完成：装系统依赖 → 复制代码到 /opt/study-room → 建虚拟环境装依赖
# → 生成 .env（随机 SECRET_KEY、数据库放 /var/lib/study-room）→ 配 systemd 守护进程
# → 配 Nginx 反向代理（80 端口）→ 启动并检查 /healthz。
# 需要先做的两件事：① 云控制台防火墙/安全组放行 80 端口；② 用有 sudo 权限的账号登录执行。
set -euo pipefail

APP_DIR=/opt/study-room
DATA_DIR=/var/lib/study-room
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(whoami)}"
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

echo "==> 1/6 安装系统依赖（python3-venv / nginx / git / rsync）"
$SUDO apt-get update -y
$SUDO apt-get install -y python3-venv python3-pip nginx git rsync curl

echo "==> 2/6 复制代码到 $APP_DIR"
$SUDO mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  $SUDO rsync -a --delete \
    --exclude '.venv' --exclude '.git' --exclude '__pycache__' \
    --exclude 'study.db*' --exclude '.env' --exclude 'deploy' \
    "$SRC_DIR"/ "$APP_DIR"/
fi
$SUDO chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR"

echo "==> 3/6 创建虚拟环境并安装依赖"
cd "$APP_DIR"
[ -d .venv ] || python3 -m venv .venv
./.venv/bin/pip install --upgrade pip -q
./.venv/bin/pip install -r requirements.txt -q

echo "==> 4/6 准备数据目录与环境变量"
$SUDO mkdir -p "$DATA_DIR"
$SUDO chown "$RUN_USER":"$RUN_USER" "$DATA_DIR"
if [ ! -f "$APP_DIR/.env" ]; then
  SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  cat > "$APP_DIR/.env" <<EOF
SECRET_KEY=$SECRET_KEY
FLASK_DEBUG=0
HOST=0.0.0.0
PORT=8000
DB_PATH=$DATA_DIR/study.db
NO_BROWSER=1
EOF
  chmod 600 "$APP_DIR/.env"
  echo "    已生成 $APP_DIR/.env（随机 SECRET_KEY，数据库在 $DATA_DIR/study.db）"
else
  echo "    已存在 $APP_DIR/.env，保持不变"
fi

echo "==> 5/6 配置 systemd 守护进程"
$SUDO tee /etc/systemd/system/study-room.service > /dev/null <<EOF
[Unit]
Description=Study Room Reservation (Flask + Gunicorn)
After=network.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/.venv/bin/gunicorn -c gunicorn.conf.py app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl daemon-reload
$SUDO systemctl enable study-room > /dev/null 2>&1 || true
$SUDO systemctl restart study-room

echo "==> 6/6 配置 Nginx 反向代理"
$SUDO tee /etc/nginx/sites-available/study-room > /dev/null <<'EOF'
server {
    listen 80;
    server_name _;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF
$SUDO ln -sf /etc/nginx/sites-available/study-room /etc/nginx/sites-enabled/study-room
$SUDO rm -f /etc/nginx/sites-enabled/default
$SUDO nginx -t
$SUDO systemctl reload nginx

echo "==> 等待服务启动并检查 /healthz ..."
sleep 2
echo "systemd 状态：$(systemctl is-active study-room || true)"
if curl -fsS http://127.0.0.1/healthz; then
  echo
  echo "部署完成！浏览器访问：http://<服务器公网IP>"
  echo "常用命令：sudo systemctl status study-room | sudo journalctl -u study-room -n 50 -f"
else
  echo
  echo "健康检查失败，请执行：sudo journalctl -u study-room -n 50 查看日志"
  exit 1
fi
