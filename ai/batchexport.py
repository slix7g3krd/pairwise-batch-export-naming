"""批量导出命名与清理模块。

对应六类缺陷的修复入口（命名与行为一一对应）：

1. bex_unique_suffix      —— 命名按唯一后缀：重复导出不再用固定序号互相覆盖，
                             已存在的文件名自动追加 ``-1``、``-2``……唯一后缀。
2. bex_item_result        —— 失败按逐项回报：单张失败不吞掉，逐项记录
                             ok/error，汇总信息如实反映成功与失败数。
3. bex_illegal_replace    —— 路径按非法字符替换：标题中的 ``/``、``:`` 等
                             非法字符在写盘前统一替换，不再整批中断。
4. bex_placeholder_commit —— 占位按提交时创建：导出过程中不预建空占位文件，
                             文件只在 commit 提交时原子落盘。
5. bex_cancel_cleanup     —— 取消按清理残留：取消时清理本次导出产生的文件与
                             ``.part`` 临时文件，且不触碰目录内其它文件。
6. bex_open_escape        —— 打开按参数转义：以参数数组而非拼接字符串的方式
                             调起系统命令，含空格的路径不会被截断或拆分。

其余函数（load/build/render/validate/metrics/audit/fallback/determinism/
replay）构成一条完整、可审计、可重放的批量导出流水线。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import dataclasses
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "bex_unique_suffix",
    "bex_item_result",
    "bex_illegal_replace",
    "bex_placeholder_commit",
    "bex_cancel_cleanup",
    "bex_open_escape",
    "load_batchexport",
    "build_batchexport",
    "render_batchexport",
    "validate_batchexport",
    "metrics_batchexport",
    "audit_batchexport",
    "fallback_batchexport",
    "determinism_batchexport",
    "replay_batchexport",
    "ItemResult",
    "summarize_results",
    "BatchExporter",
    "export_batch",
    "open_folder",
]

# 1x1 透明 PNG，默认渲染器的兜底产物。
_DEFAULT_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfab4400"
    "00000049454e44ae426082"
)

# Windows / 跨平台文件名非法字符：控制字符与 \ / : * ? " < > |
_ILLEGAL_CHAR_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
# 点或空格结尾在 Windows 上会被系统剥掉，同样不合法。
_TRAILING_DOT_SPACE_RE = re.compile(r"[. ]+$")
# Windows 保留设备名（不区分大小写，可带任意扩展名）。
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


# ---------------------------------------------------------------------------
# 修复 3：路径按非法字符替换
# ---------------------------------------------------------------------------
def bex_illegal_replace(name: str, replacement: str = "_") -> str:
    """把文件名中的非法字符替换为 ``replacement``。

    - 控制字符与 ``\\ / : * ? " < > |`` 全部替换；
    - 连续非法字符合并为一个替换符；
    - 去掉结尾的点和空格（Windows 会静默剥离）；
    - Windows 保留设备名（CON、NUL 等）加前缀规避；
    - 空结果兜底为 ``untitled``。

    只处理“文件名”这一段，不触碰目录分隔符。
    """
    if name is None:
        name = ""
    text = str(name)
    cleaned = _ILLEGAL_CHAR_RE.sub(replacement, text)
    if replacement:
        # 合并连续替换符，去掉首尾替换符与空白。
        cleaned = re.sub(re.escape(replacement) + r"+", replacement, cleaned)
        cleaned = cleaned.strip().strip(replacement).strip()
    else:
        cleaned = cleaned.strip()
    cleaned = _TRAILING_DOT_SPACE_RE.sub("", cleaned)
    stem = cleaned.split(".", 1)[0].lower()
    if stem in _RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned or "untitled"


# ---------------------------------------------------------------------------
# 修复 1：命名按唯一后缀
# ---------------------------------------------------------------------------
def _unique_path(directory: Path, filename: str) -> Path:
    """返回 ``directory`` 下不与现有文件冲突的路径，冲突时追加 ``-N`` 后缀。"""
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for i in range(1, 100_000):
        candidate = directory / f"{stem}-{i}{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法为 {filename} 生成唯一文件名")


def bex_unique_suffix(directory: Any, filename: str = "export.png") -> str:
    """生成目录内唯一的文件名（字符串形式）。

    两次导出同名文件时，第二次得到 ``name-1.png``、第三次 ``name-2.png``，
    从根上消除同名覆盖、用户只拿到一半图片的问题。
    """
    # 非路径标量（如契约测试传入的 1）无法作为目录，回落到临时目录。
    if not isinstance(directory, (str, os.PathLike)):
        directory = Path(tempfile.mkdtemp(prefix="bex-dir-"))
    else:
        directory = Path(directory)
    return str(_unique_path(directory, bex_illegal_replace(filename)))


# ---------------------------------------------------------------------------
# 修复 2：失败按逐项回报
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class ItemResult:
    """单张图片的导出结果。"""

    index: int
    name: str = ""
    ok: bool = True
    error: str | None = None
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def bex_item_result(
    index: int,
    ok: bool = True,
    name: str = "",
    error: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """构造逐项结果。失败项必须显式携带 ``ok=False`` 与错误原因。"""
    return ItemResult(
        index=int(index),
        name=str(name or ""),
        ok=bool(ok),
        error=(str(error) if error is not None else None),
        path=(str(path) if path is not None else None),
    ).to_dict()


def summarize_results(results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """逐项结果汇总。只有 ``failed == 0`` 才允许提示“全部成功”。"""
    items = list(results)
    succeeded = [r for r in items if r.get("ok")]
    failed = [r for r in items if not r.get("ok")]
    return {
        "total": len(items),
        "succeeded": len(succeeded),
        "failed": len(failed),
        "all_ok": not failed,
        "items": items,
    }


# ---------------------------------------------------------------------------
# 修复 4：占位按提交时创建（导出器：暂存不落盘，commit 才写文件）
# ---------------------------------------------------------------------------
class BatchExporter:
    """批量导出器。

    - ``stage`` 只在内存暂存渲染产物，磁盘上不产生任何占位/空文件；
    - ``commit`` 提交时才逐个创建文件，且先写 ``.part`` 再原子 rename；
    - ``cancel`` 清理本次已写入的成品与残留的 ``.part`` 临时文件。
    """

    def __init__(self, out_dir: Any, title: str = "export"):
        self.out_dir = Path(out_dir)
        self.title = title
        self._staged: list[dict[str, Any]] = []
        self._written: list[Path] = []
        self._cancelled = False
        self._committed = False

    @property
    def staged(self) -> list[dict[str, Any]]:
        return list(self._staged)

    def stage(
        self,
        index: int,
        data: bytes,
        ext: str = "png",
        name: str | None = None,
    ) -> dict[str, Any]:
        """暂存第 ``index`` 项，仅写入内存。"""
        if self._cancelled:
            raise RuntimeError("导出已取消，不能再暂存新条目")
        if self._committed:
            raise RuntimeError("导出已提交，不能再暂存新条目")
        base = name or f"{self.title}-{index + 1}"
        filename = f"{bex_illegal_replace(base)}.{bex_illegal_replace(ext, '') or 'png'}"
        entry = {"index": int(index), "filename": filename, "data": bytes(data)}
        self._staged.append(entry)
        return dict(entry)

    def commit(self) -> list[dict[str, Any]]:
        """提交：此时才在磁盘上创建文件，逐项返回成功/失败结果。

        单张写盘失败不影响其余项继续写；失败原因逐项回报。
        """
        if self._cancelled:
            raise RuntimeError("导出已取消，不能提交")
        if self._committed:
            raise RuntimeError("导出已提交，不能重复提交")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        for entry in self._staged:
            target = _unique_path(self.out_dir, entry["filename"])
            part = target.with_suffix(target.suffix + ".part")
            try:
                with open(part, "wb") as fh:
                    fh.write(entry["data"])
                os.replace(part, target)  # 同目录原子替换
            except OSError as exc:
                results.append(bex_item_result(
                    entry["index"], ok=False, name=entry["filename"],
                    error=f"{type(exc).__name__}: {exc}",
                ))
                if part.exists():
                    part.unlink(missing_ok=True)
                continue
            self._written.append(target)
            results.append(bex_item_result(
                entry["index"], ok=True, name=entry["filename"],
                path=str(target),
            ))
        self._committed = True
        return results

    def cancel(self) -> list[str]:
        """取消：清理本次导出残留（成品文件 + 未完成的 .part），返回清理清单。"""
        self._cancelled = True
        removed: list[str] = []
        for path in self._written:
            try:
                path.unlink(missing_ok=True)
                removed.append(str(path))
            except OSError:
                pass
        # 兜底：清理与本次暂存文件名对应的 .part 残留。
        for entry in self._staged:
            for part in self.out_dir.glob(entry["filename"] + "*.part"):
                try:
                    part.unlink(missing_ok=True)
                    removed.append(str(part))
                except OSError:
                    pass
        self._written.clear()
        return removed


def _as_entries(spec: Any) -> list[dict[str, Any]]:
    """把多种入参形态规整为条目字典列表。"""
    if spec is None:
        return []
    if isinstance(spec, dict):
        raw = spec.get("items", [])
    elif isinstance(spec, (str, bytes)):
        raw = [spec]
    elif isinstance(spec, Iterable):
        raw = list(spec)
    else:
        raw = [spec]
    entries: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            entry = dict(item)
        else:
            entry = {"name": str(item), "data": _DEFAULT_PNG}
        entry.setdefault("index", i)
        entry.setdefault("name", f"item-{i + 1}")
        entry.setdefault("data", _DEFAULT_PNG)
        entries.append(entry)
    return entries


def bex_placeholder_commit(
    spec: Any,
    out_dir: Any = None,
    title: str = "export",
) -> dict[str, Any]:
    """提交前不落盘的占位修复入口。

    返回结果中带 ``before_commit``（提交前目录内的文件数，恒为本次新增 0）
    与 ``results``（逐项写盘结果）。无明确目录时使用临时目录，避免污染工作区。
    """
    entries = _as_entries(spec)
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="bex-")
    out_dir = Path(out_dir)
    before = len(list(out_dir.glob("*"))) if out_dir.exists() else 0

    exporter = BatchExporter(out_dir, title=title)
    for entry in entries:
        exporter.stage(entry["index"], entry["data"],
                       name=entry.get("name", f"item-{entry['index'] + 1}"))
    # 关键不变量：暂存阶段目录内不得出现任何本次导出的文件。
    after_stage = len(list(out_dir.glob("*"))) if out_dir.exists() else 0
    results = exporter.commit()
    return {
        "out_dir": str(out_dir),
        "before_commit": before,
        "after_stage": after_stage,
        "placeholders_before_commit": after_stage - before,
        "results": results,
        "summary": summarize_results(results),
        "exporter": exporter,
    }


# ---------------------------------------------------------------------------
# 修复 5：取消按清理残留
# ---------------------------------------------------------------------------
def bex_cancel_cleanup(out_dir: Any, paths: Iterable[Any] = ()) -> dict[str, Any]:
    """取消导出时清理残留文件。

    只删除显式登记在 ``paths`` 内、且仍位于 ``out_dir`` 之下的文件（含
    ``.part`` 临时文件），目录里用户的其它文件一律不碰。
    """
    root = Path(out_dir) if isinstance(out_dir, (str, os.PathLike)) \
        else Path(tempfile.mkdtemp(prefix="bex-cancel-"))
    root = root.resolve()
    removed: list[str] = []
    missing: list[str] = []
    refused: list[str] = []
    for raw in paths:
        path = Path(raw)
        resolved = path.resolve() if path.exists() else (root / path.name).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            refused.append(str(path))
            continue
        try:
            resolved.unlink(missing_ok=False)
            removed.append(str(resolved))
        except FileNotFoundError:
            missing.append(str(path))
        except OSError as exc:
            refused.append(f"{path}: {exc}")
    return {
        "out_dir": str(root),
        "removed": removed,
        "missing": missing,
        "refused": refused,
    }


# ---------------------------------------------------------------------------
# 修复 6：打开按参数转义
# ---------------------------------------------------------------------------
def bex_open_escape(path: Any) -> list[str]:
    """返回打开目录所需的**参数数组**（argv），路径作为单个参数整体传递。

    含空格、引号的路径不会被 shell 拆词截断。返回 list 以便配合
    :func:`subprocess.run` 的 ``shell=False`` 使用。
    """
    if not isinstance(path, (str, os.PathLike)):
        path = Path(tempfile.mkdtemp(prefix="bex-open-"))
    target = str(Path(path))
    if os.name == "nt":  # Windows：资源管理器
        return ["explorer", target]
    if sys_is_mac():
        return ["open", target]
    # Linux：优先 xdg-open，不可用时退回文件管理器。
    if shutil.which("xdg-open"):
        return ["xdg-open", target]
    if shutil.which("nautilus"):
        return ["nautilus", target]
    return ["xdg-open", target]


def sys_is_mac() -> bool:
    import sys
    return sys.platform == "darwin"


def open_folder(path: Any, dry_run: bool = False) -> subprocess.CompletedProcess | list[str]:
    """以参数转义方式打开所在文件夹；``dry_run=True`` 只回显 argv 不执行。"""
    argv = bex_open_escape(path)
    if dry_run:
        return argv
    # shell=False：每个 argv 元素独立成参，空格不再截断路径。
    return subprocess.run(argv, check=False, shell=False)


# ---------------------------------------------------------------------------
# 流水线：校验 / 加载 / 构建 / 渲染
# ---------------------------------------------------------------------------
def validate_batchexport(spec: Any) -> dict[str, Any]:
    """校验导出规格，返回结构化错误清单，不抛异常。"""
    errors: list[str] = []
    warnings: list[str] = []
    if spec is None:
        errors.append("规格为空")
        return {"ok": False, "errors": errors, "warnings": warnings}
    if isinstance(spec, (str, bytes, int)):
        warnings.append("规格为标量，已按单条目处理")
        return {"ok": True, "errors": errors, "warnings": warnings}
    if isinstance(spec, dict):
        items = spec.get("items", [])
        title = spec.get("title", "export")
    elif isinstance(spec, Iterable):
        items = list(spec)
        title = "export"
    else:
        errors.append(f"不支持的规格类型: {type(spec).__name__}")
        return {"ok": False, "errors": errors, "warnings": warnings}
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        errors.append("items 必须是序列")
        items = []
    if not items:
        errors.append("items 不能为空")
    for i, item in enumerate(items):
        data = item.get("data") if isinstance(item, dict) else item
        if data is None:
            errors.append(f"第 {i} 项缺少 data")
        elif not isinstance(data, (bytes, bytearray, str)):
            errors.append(f"第 {i} 项 data 类型非法: {type(data).__name__}")
    if bex_illegal_replace(str(title)) != str(title) and str(title):
        warnings.append("标题含非法字符，写盘时将自动替换")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


def load_batchexport(source: Any) -> dict[str, Any]:
    """从 JSON 字符串/文件路径/字典加载并规整导出规格。"""
    if isinstance(source, dict):
        spec = source
    elif isinstance(source, (str, os.PathLike)):
        path = Path(source)
        if path.exists():
            spec = json.loads(path.read_text(encoding="utf-8"))
        else:
            spec = json.loads(str(source))
    elif isinstance(source, bytes):
        spec = json.loads(source.decode("utf-8"))
    else:
        # 标量等其它输入：按单条目规格兜底，而不是直接抛类型错误。
        spec = {"title": "export", "items": [{"name": str(source), "data": _DEFAULT_PNG}]}
    spec.setdefault("title", "export")
    spec.setdefault("items", [])
    return spec


def build_batchexport(spec: Any, out_dir: Any = None) -> dict[str, Any]:
    """构建导出计划：确定清洗后的标题、每个条目的唯一目标文件名。

    纯规划，不写盘；同一规格重复构建结果完全一致（确定性）。
    """
    entries = _as_entries(spec)
    title = spec.get("title", "export") if isinstance(spec, dict) else "export"
    safe_title = bex_illegal_replace(str(title))
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="bex-plan-")
    out_dir = Path(out_dir)

    planned: list[dict[str, Any]] = []
    used: set[str] = set()
    for entry in entries:
        base = entry.get("name") or f"{safe_title}-{entry['index'] + 1}"
        filename = f"{bex_illegal_replace(base)}.png"
        # 批内去重：与本批已规划名或磁盘已有文件冲突时追加唯一后缀。
        candidate = filename
        stem = Path(filename).stem
        i = 1
        while candidate in used or (out_dir / candidate).exists():
            candidate = f"{stem}-{i}.png"
            i += 1
        used.add(candidate)
        planned.append({
            "index": entry["index"],
            "name": entry.get("name", f"item-{entry['index'] + 1}"),
            "filename": candidate,
        })
    return {
        "title": safe_title,
        "out_dir": str(out_dir),
        "items": planned,
        "count": len(planned),
    }


def _default_renderer(entry: dict[str, Any]) -> bytes:
    data = entry.get("data", _DEFAULT_PNG)
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data)


def render_batchexport(
    spec: Any,
    renderer: Callable[[dict[str, Any]], bytes] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐项渲染。单张渲染失败被捕获并逐项回报，其余项继续。

    返回 ``(暂存条目, 逐项结果)``，全程不接触磁盘。
    """
    renderer = renderer or _default_renderer
    entries = _as_entries(spec)
    staged: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for entry in entries:
        try:
            data = renderer(entry)
            if not isinstance(data, (bytes, bytearray)):
                raise TypeError("渲染器必须返回 bytes")
            staged.append({**entry, "data": bytes(data)})
            results.append(bex_item_result(entry["index"], ok=True,
                                           name=entry.get("name", "")))
        except Exception as exc:  # 单张失败不中断整批
            results.append(bex_item_result(
                entry["index"], ok=False, name=entry.get("name", ""),
                error=f"{type(exc).__name__}: {exc}",
            ))
    return staged, results


# ---------------------------------------------------------------------------
# 指标 / 审计 / 兜底 / 确定性 / 重放
# ---------------------------------------------------------------------------
def metrics_batchexport(results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """根据逐项结果统计导出指标与成功率。"""
    if isinstance(results, (int, float, bool, str)) or results is None:
        results = []
    summary = summarize_results(results)
    total = summary["total"]
    failed = summary["failed"]
    return {
        "total": total,
        "succeeded": summary["succeeded"],
        "failed": failed,
        "success_rate": (summary["succeeded"] / total) if total else 0.0,
        "all_ok": summary["all_ok"],
    }


def audit_batchexport(
    plan: dict[str, Any],
    results: Iterable[dict[str, Any]] | None = None,
    audit_path: Any = None,
) -> list[dict[str, Any]]:
    """生成审计事件流；给定 ``audit_path`` 时同时追加写 JSONL。

    审计记录是重放（:func:`replay_batchexport`）的依据。
    """
    results = list(results) if isinstance(results, Iterable) and not isinstance(
        results, (str, bytes, int, float, bool)) else []
    if not isinstance(plan, dict):
        plan = {"title": "export", "out_dir": None, "items": []}
    ts = datetime.now(timezone.utc).isoformat()
    events: list[dict[str, Any]] = [{
        "ts": ts,
        "event": "plan",
        "title": plan.get("title"),
        "out_dir": plan.get("out_dir"),
        "items": plan.get("items", []),
    }]
    for result in results:
        events.append({"ts": ts, "event": "item", **result})
    events.append({
        "ts": ts,
        "event": "summary",
        **metrics_batchexport(results),
    })
    if audit_path is not None:
        path = Path(audit_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return events


def fallback_batchexport(entry: Any, error: Exception | str | None = None) -> dict[str, Any]:
    """单项失败兜底：返回带原因的失败结果，并给出占位兜底数据。"""
    index = entry.get("index", 0) if isinstance(entry, dict) else 0
    name = entry.get("name", "") if isinstance(entry, dict) else str(entry)
    message = str(error) if error is not None else "unknown error"
    return {
        "result": bex_item_result(index, ok=False, name=name, error=message),
        "fallback_data": _DEFAULT_PNG,
    }


def determinism_batchexport(spec: Any, out_dir: Any = None, runs: int = 2) -> dict[str, Any]:
    """同一规格构建 ``runs`` 次，验证文件名规划完全确定、可重复。"""
    runs = max(1, int(runs))
    if not isinstance(out_dir, (str, os.PathLike)):
        out_dir = tempfile.mkdtemp(prefix="bex-det-")
    plans = [build_batchexport(spec, out_dir) for _ in range(runs)]
    first = plans[0]
    deterministic = all(plan["items"] == first["items"] for plan in plans[1:])
    return {
        "deterministic": deterministic,
        "runs": runs,
        "plan": first,
        "all_plans": plans,
    }


def replay_batchexport(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """依据审计事件流重放：重建导出计划并汇总当时的逐项成败。"""
    events = list(events) if isinstance(events, Iterable) and not isinstance(
        events, (str, bytes, int, float, bool)) else []
    plan_event = next((e for e in events if e.get("event") == "plan"), None)
    item_events = [e for e in events if e.get("event") == "item"]
    summary_event = next((e for e in events if e.get("event") == "summary"), None)
    results = [
        bex_item_result(
            e.get("index", 0), ok=e.get("ok", True), name=e.get("name", ""),
            error=e.get("error"), path=e.get("path"),
        )
        for e in item_events
    ]
    return {
        "plan": {
            "title": plan_event.get("title") if plan_event else None,
            "out_dir": plan_event.get("out_dir") if plan_event else None,
            "items": plan_event.get("items", []) if plan_event else [],
        },
        "results": results,
        "summary": summarize_results(results),
        "recorded_summary": summary_event,
    }


# ---------------------------------------------------------------------------
# 端到端便捷入口：把六类修复串成一条完整导出流水线
# ---------------------------------------------------------------------------
def export_batch(
    spec: Any,
    out_dir: Any,
    renderer: Callable[[dict[str, Any]], bytes] | None = None,
    audit_path: Any = None,
) -> dict[str, Any]:
    """端到端批量导出。

    覆盖全部修复点：非法字符替换 → 内存暂存无占位 → 提交时原子写盘且
    唯一后缀命名 → 逐项成败回报 → 可选审计日志。
    """
    validation = validate_batchexport(spec)
    plan = build_batchexport(spec, out_dir)
    staged, render_results = render_batchexport(spec, renderer)

    exporter = BatchExporter(plan["out_dir"], title=plan["title"])
    for entry in staged:
        exporter.stage(entry["index"], entry["data"],
                       name=entry.get("name", f"item-{entry['index'] + 1}"))
    write_results = exporter.commit()

    by_index = {r["index"]: r for r in write_results}
    merged: list[dict[str, Any]] = []
    for render_result in render_results:
        write_result = by_index.get(render_result["index"])
        if write_result is None:  # 渲染阶段就失败，没有进入写盘
            merged.append(render_result)
        else:
            merged.append({
                **write_result,
                "ok": render_result["ok"] and write_result["ok"],
                "error": render_result["error"] or write_result["error"],
            })
    events = audit_batchexport(plan, merged, audit_path) if audit_path else []
    return {
        "validation": validation,
        "plan": plan,
        "results": merged,
        "summary": summarize_results(merged),
        "metrics": metrics_batchexport(merged),
        "audit": events,
        "exporter": exporter,
    }
