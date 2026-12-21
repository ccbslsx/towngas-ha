"""账单归档：把 twon gas coordinator 抓到的账单历史落地为 json 存档。

设计要点（与 maswater/archive.py 保持同一外壳，但两集成不能互相 import，故各存一份）：
- 只写账单字段白名单，排除姓名/地址/手机号/token/OpenID（白名单本身即脱敏）。
- 每户一份：<config>/bill_archive/gas_<account>.json
- 统一外壳：{source, account, updated_at, records[]}
- 按账期(yrMonth)去重合并；写前留 .bak；原子写(os.replace)防写一半损坏。
- 全部逻辑包 try/except，落盘失败只记日志，绝不影响集成传感器。

⚠️ 本模块运行时生成的 json 含户号(account)，属本地存档，禁止提交到公开仓库。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

ARCHIVE_DIR = "bill_archive"
SOURCE = "gas"
_KEY_FIELD = "yrMonth"

# 账单字段白名单：只写这些，其他一律不落盘（天然排除 sub_info 里的姓名/地址、token、savingSum）。
_RECORD_FIELDS = (
    "yrMonth",        # 账期 YYYYMM
    "amount",         # 用气量 m³
    "chrgSum",        # 金额（原值透传，单位见 amount_unit_note）
    "currReading",    # 本次抄表
    "lastReading",    # 上次抄表
    "totalUnpaidFee", # 欠费
    "unpaidLateFee",  # 违约金
)


def _filter_record(raw: dict[str, Any]) -> dict[str, Any]:
    """白名单过滤单条账单。"""
    rec = {k: raw.get(k) for k in _RECORD_FIELDS if raw.get(k) is not None}
    # 阶梯明细是账单数据、不含 PII，原样保留（结构复杂，不强行展开）
    if raw.get("stepFeeResults"):
        rec["stepFeeResults"] = raw["stepFeeResults"]
    return rec


def _merged_records(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """按账期去重合并：incoming 覆盖同账期的旧记录，按账期升序。"""
    by_key: dict[str, dict] = {}
    for r in existing:
        k = str(r.get(_KEY_FIELD, ""))
        if k:
            by_key[k] = r
    for r in incoming:
        k = str(r.get(_KEY_FIELD, ""))
        if k:
            by_key[k] = r
    return [by_key[k] for k in sorted(by_key)]


def _write_sync(path: Path, payload: dict) -> None:
    """原子写：有旧文件先留 .bak；写 tmp + fsync，再 os.replace。"""
    if path.exists():
        try:
            os.replace(path, path.with_name(path.name + ".bak"))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("归档备份失败 %s: %s", path.name, err)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".arch_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def async_archive(
    hass: HomeAssistant,
    account: str,
    bills: list[dict[str, Any]],
) -> None:
    """把某户的账单落盘。任何异常都吞掉，只记日志——绝不影响集成。"""
    try:
        if not bills:
            return
        incoming = [_filter_record(b) for b in bills if isinstance(b, dict)]
        incoming = [r for r in incoming if r.get(_KEY_FIELD)]
        if not incoming:
            return

        base = Path(hass.config.path(ARCHIVE_DIR))
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"gas_{account}.json"

        existing: list[dict] = []
        if path.exists():
            try:
                with open(path, encoding="utf-8") as f:
                    existing = json.load(f).get("records", []) or []
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("归档旧文件读取失败，将重建 %s: %s", path.name, err)
                existing = []

        payload = {
            "source": SOURCE,
            "account": account,
            "updated_at": dt_util.now().isoformat(),
            "amount_unit_note": "chrgSum 原值透传：营业厅单位为分，vcc-cbs 单位未确认，未做换算",
            "records": _merged_records(existing, incoming),
        }
        await hass.async_add_executor_job(_write_sync, path, payload)
        _LOGGER.debug("燃气账单归档已写 %s (%d 条)", path.name, len(payload["records"]))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("燃气账单归档失败(不影响集成) %s: %s", account, err)
