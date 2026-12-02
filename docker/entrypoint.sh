#!/bin/sh
# 数据目录为空时由 SnapshotStore 自动播种内置样例；挂载卷已存在数据则原样使用。
set -e

: "${VIBRATION_DATA_ROOT:=/data}"
mkdir -p "$VIBRATION_DATA_ROOT"

# 单 worker + 多线程：快照引用与写锁在进程内共享；查询不持写锁，更正期间照常服务。
# 'app:create_app()' 为工厂调用写法，兼容 gunicorn 22/23/27（27 已移除 --factory）。
exec gunicorn \
    'app:create_app()' \
    --bind 0.0.0.0:8000 \
    --workers 1 \
    --threads 8 \
    --timeout 60
