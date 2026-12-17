#!/usr/bin/env python3
"""刷新官方数据并导出 GitHub Pages 用的 JSON。

用法：
    python scripts/export_public_data.py            # 只使用现有缓存重新导出
    python scripts/export_public_data.py --refresh  # 先联网抓取官方数据，再导出
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from datasource import INDEX_META, DataManager, build_mobile_payload  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="导出股债利差静态 JSON")
    parser.add_argument("--refresh", action="store_true", help="先联网刷新官方数据")
    parser.add_argument("--cache", default=str(ROOT / "data" / "cache.json"), help="缓存文件路径")
    parser.add_argument("--site", default=str(ROOT / "site"), help="静态站点目录")
    args = parser.parse_args()

    cache_path = Path(args.cache)
    site_dir = Path(args.site)
    manager = DataManager(cache_path, cache_path if cache_path.exists() else None)

    if args.refresh:
        result = manager.refresh_official(force_legu=False)
        print(
            "官方数据刷新：",
            "成功" if result.get("ok") else "部分失败",
            "| 错误：",
            result.get("errors") or "无",
        )

    dash = manager.dashboard()
    out_dir = site_dir / "data"
    out_dir.mkdir(parents=True, exist_ok=True)

    written = 0
    for meta in INDEX_META:
        try:
            payload = build_mobile_payload(dash, meta["id"])
        except Exception as exc:  # noqa: BLE001
            print(f"跳过 {meta['name']}：{exc}")
            continue
        target = out_dir / f"{meta['id']}.json"
        target.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        written += 1
        latest = next((c.get("latest") for c in payload["cards"] if c["id"] == meta["id"]), None)
        print(
            f"{meta['name']}: {target.name} "
            f"{latest['date'] if latest else '-'} 利差 {latest['spread'] if latest else '-'}% "
            f"PE {latest['pe'] if latest else '-'}"
        )

    print(f"exported {written} index JSON files to {out_dir}")
    return 0 if written else 1


if __name__ == "__main__":
    raise SystemExit(main())
