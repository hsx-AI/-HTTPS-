"""CLI: python -m dashboard_api.intranet_doc_monitor [--once|--plan|--status]."""
from __future__ import annotations

import argparse
import json
import sys

from .collector import CollectSkipped, log, run_collect
from .config import load_config
from .queries import get_overview_section
from .store import ensure_migrated, migrate, plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='核电内网文档名称变更监控采集')
    parser.add_argument('--once', action='store_true', help='执行一轮采集（手动或 systemd oneshot）')
    parser.add_argument('--plan', action='store_true', help='只读报告待执行迁移，不写库')
    parser.add_argument('--migrate', action='store_true', help='执行本监控库待执行迁移')
    parser.add_argument('--status', action='store_true', help='输出看板可读状态 JSON')
    parser.add_argument('--check-config', action='store_true', help='检查凭据是否已配置（不登录）')
    args = parser.parse_args(argv)

    if args.plan:
        print(json.dumps(plan(), ensure_ascii=False, indent=2))
        return 0
    if args.migrate:
        result = migrate()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        print(json.dumps(get_overview_section(), ensure_ascii=False, indent=2))
        return 0
    if args.check_config:
        cfg = load_config()
        payload = {
            'configured': cfg.configured,
            'missing': list(cfg.missing),
            'envFile': str(cfg.env_file),
            'baseUrl': cfg.base_url,
            'rootFolderId': cfg.root_folder_id,
            'rootFolderName': cfg.root_folder_name,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if cfg.configured else 2
    if args.once:
        cfg = load_config()
        if not cfg.configured:
            log('未配置凭据，退出（不影响看板）')
            return 0
        ensure_migrated()
        try:
            result = run_collect(cfg)
        except CollectSkipped as exc:
            log(str(exc))
            return 0
        log(result.message)
        return 0 if result.ok else 1

    parser.print_help()
    return 2


if __name__ == '__main__':
    sys.exit(main())
