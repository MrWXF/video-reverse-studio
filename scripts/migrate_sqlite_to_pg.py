# -*- coding: utf-8 -*-
"""一次性迁移：把本地 data/app.db（SQLite）的数据搬进 PostgreSQL。

用法：
    .venv/Scripts/python.exe scripts/migrate_sqlite_to_pg.py <目标PG连接URL> [源SQLite路径]

- 目标库需已存在且为空（建表由脚本完成，幂等）；
- 按外键依赖顺序逐表复制，保留原主键；
- 复制完成后把 Integer 自增主键的序列拨到 MAX(id)，避免后续插入撞主键。
"""
import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# 允许从项目根直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import Integer, create_engine, inspect, text

from app.models import Base


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    dst_url = sys.argv[1]
    src_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("data/app.db")
    if not src_path.exists():
        print(f"源库不存在：{src_path}（无需迁移）")
        return

    src = create_engine(f"sqlite:///{src_path.as_posix()}")
    dst = create_engine(dst_url)

    # 目标库建表（幂等，已存在则跳过）
    Base.metadata.create_all(dst)

    src_insp = inspect(src)
    dst_insp = inspect(dst)
    # 简单防呆：目标任意业务表已有数据则拒绝，避免重复灌入
    with dst.connect() as check:
        for name in dst_insp.get_table_names():
            n = check.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar()
            if n:
                print(f"目标表 {name} 已有 {n} 行，拒绝迁移（如需重灌请先清库）")
                sys.exit(1)

    total = 0
    with src.connect() as s, dst.begin() as d:
        for table in Base.metadata.sorted_tables:
            if not src_insp.has_table(table.name):
                continue
            rows = [dict(r) for r in s.execute(table.select()).mappings()]
            if rows:
                d.execute(table.insert(), rows)
            total += len(rows)
            print(f"{table.name}: {len(rows)} 行")

        # 自增序列对齐：SQLite 里手工指定过的 id 不会推进 PG 序列
        for table in Base.metadata.sorted_tables:
            for col in table.primary_key.columns:
                if col.autoincrement is True and isinstance(col.type, Integer):
                    seq = f"{table.name}_{col.name}_seq"
                    d.execute(
                        text(
                            f"SELECT setval('{seq}', COALESCE("
                            f"(SELECT MAX({col.name}) FROM {table.name}), 1))"
                        )
                    )

    print(f"完成：共迁移 {total} 行")


if __name__ == "__main__":
    main()
