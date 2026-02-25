#!/bin/bash
# 启动 Telegram Affiliate Bot
# 运行前清除代理，避免与 SOCKS 代理冲突

cd "$(dirname "$0")"

unset http_proxy
unset https_proxy
unset HTTP_PROXY
unset HTTPS_PROXY
unset ALL_PROXY
unset all_proxy

source venv/bin/activate
exec python bot.py
