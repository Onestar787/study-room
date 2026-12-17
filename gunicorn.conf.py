"""Gunicorn 生产环境配置（IaaS 的 systemd、Dockerfile 和 PaaS 的 Procfile 都用这一份）。

为什么 workers=1、threads=4：
- 应用用的是 SQLite 单文件数据库，多个进程同时写容易互相等锁；1 个进程 + 4 个线程
  既能并发处理请求，又不会出现跨进程写锁问题（配合 app.py 里的 WAL 和 busy_timeout）。
- 绑定地址从环境变量 PORT 读取：PaaS 平台会自动注入 PORT；本地/Docker 没设时默认 8000。
"""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = 1
threads = 4
timeout = 30
accesslog = "-"   # 访问日志输出到标准输出，方便在 PaaS 控制台或 journalctl 里查看
errorlog = "-"
