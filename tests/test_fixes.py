"""六类导出缺陷的回归测试，每个测试对应用户描述的一个修复点。"""

import subprocess
from pathlib import Path

import pytest

import ai.batchexport as bex


# 修复 1：命名按唯一后缀 —— 导出两次不得互相覆盖
def test_unique_suffix_repeated_exports_do_not_overwrite(tmp_path):
    spec = {"title": "旅行日记", "items": [{"name": "封面"}, {"name": "内页"}]}
    first = bex.export_batch(spec, tmp_path)
    second = bex.export_batch(spec, tmp_path)

    assert first["summary"]["all_ok"] and second["summary"]["all_ok"]
    files = sorted(p.name for p in tmp_path.glob("*.png"))
    # 两批各 2 张，共 4 个不同文件，没有覆盖
    assert len(files) == 4
    assert len(set(files)) == 4
    assert all((tmp_path / name).stat().st_size > 0 for name in files)
    # 后缀递增
    assert any(name.endswith("-1.png") for name in files)


def test_unique_suffix_helper_conflict(tmp_path):
    (tmp_path / "a.png").write_bytes(b"old")
    new_name = bex.bex_unique_suffix(tmp_path, "a.png")
    Path(tmp_path, new_name).write_bytes(b"new")
    assert (tmp_path / "a.png").read_bytes() == b"old"
    assert Path(tmp_path, new_name).read_bytes() == b"new"
    assert Path(new_name).name == "a-1.png"


# 修复 2：失败按逐项回报 —— 单张失败其余继续，且不能谎报全部成功
def test_item_failure_is_reported_per_item(tmp_path):
    def flaky_renderer(entry):
        if entry["index"] == 1:
            raise RuntimeError("磁盘抖动")
        return b"img-bytes"

    spec = {"title": "t", "items": [{"name": "ok1"}, {"name": "boom"}, {"name": "ok2"}]}
    out = bex.export_batch(spec, tmp_path, renderer=flaky_renderer)

    assert out["summary"]["total"] == 3
    assert out["summary"]["succeeded"] == 2
    assert out["summary"]["failed"] == 1
    assert out["summary"]["all_ok"] is False
    failed = [r for r in out["results"] if not r["ok"]]
    assert len(failed) == 1 and failed[0]["index"] == 1
    assert "磁盘抖动" in failed[0]["error"]
    # 其余两张照常写盘
    assert len(list(tmp_path.glob("*.png"))) == 2
    assert out["metrics"]["success_rate"] == pytest.approx(2 / 3)


# 修复 3：路径按非法字符替换 —— 斜杠/冒号不再让整批中断
def test_illegal_title_characters_are_replaced(tmp_path):
    spec = {"title": "2026/12:03 汇报?*", "items": [{"name": "a/b:c"}]}
    out = bex.export_batch(spec, tmp_path)

    assert out["summary"]["all_ok"] is True
    for path in tmp_path.glob("*"):
        assert not any(ch in path.name for ch in '\\/:*?"<>|')


def test_illegal_replace_direct():
    assert bex.bex_illegal_replace("a/b:c?d") == "a_b_c_d"
    assert bex.bex_illegal_replace("///") == "untitled"
    assert bex.bex_illegal_replace("CON").startswith("_")
    assert bex.bex_illegal_replace("报告 最终版 ") == "报告 最终版"


# 修复 4：占位按提交时创建 —— 暂存阶段磁盘上不得出现空文件
def test_no_placeholder_files_before_commit(tmp_path):
    exporter = bex.BatchExporter(tmp_path, title="t")
    for i in range(5):
        exporter.stage(i, b"data")
    # 提交前目录为空：取消后不会残留任何空占位文件
    assert list(tmp_path.glob("*")) == []
    exporter.cancel()
    assert list(tmp_path.glob("*")) == []

    result = bex.bex_placeholder_commit(
        {"title": "t", "items": [{"name": "x"}, {"name": "y"}]}, tmp_path
    )
    assert result["placeholders_before_commit"] == 0
    assert len(list(tmp_path.glob("*.png"))) == 2


# 修复 5：取消按清理残留 —— 只清本次残留，不碰用户其它文件
def test_cancel_cleans_only_batch_residue(tmp_path):
    keep = tmp_path / "用户原有文件.txt"
    keep.write_text("重要")
    part = tmp_path / "export-1.png.part"
    part.write_bytes(b"half")
    done = tmp_path / "export-2.png"
    done.write_bytes(b"full")

    report = bex.bex_cancel_cleanup(tmp_path, [part, done])

    assert not part.exists() and not done.exists()
    assert keep.exists()
    assert str(part) in report["removed"] and str(done) in report["removed"]

    # 越界路径拒绝删除
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("x")
    report2 = bex.bex_cancel_cleanup(tmp_path, [outside])
    assert outside.exists()
    assert report2["refused"]


def test_exporter_cancel_removes_written_and_parts(tmp_path):
    exporter = bex.BatchExporter(tmp_path, title="t")
    exporter.stage(0, b"aaa")
    exporter.stage(1, b"bbb")
    exporter.commit()
    assert len(list(tmp_path.glob("*.png"))) == 2
    removed = exporter.cancel()
    assert len(removed) == 2
    assert list(tmp_path.glob("*.png")) == []


# 修复 6：打开按参数转义 —— 含空格路径作为单个 argv 参数
def test_open_command_escapes_spaces(tmp_path, monkeypatch):
    target = tmp_path / "导出 目录 带空格"
    target.mkdir()
    argv = bex.bex_open_escape(target)

    assert argv[-1] == str(target)  # 路径是完整的单个参数，未被空格拆断
    assert all(" " not in token or token == str(target) for token in argv)

    captured = {}

    def fake_run(cmd, check=False, shell=False):
        captured["cmd"] = cmd
        captured["shell"] = shell
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(bex.subprocess, "run", fake_run)
    bex.open_folder(target)
    assert captured["cmd"][-1] == str(target)
    assert captured["shell"] is False


# 流水线其余能力：审计与重放闭环、确定性
def test_audit_replay_and_determinism(tmp_path):
    spec = {"title": "审计/批", "items": [{"name": "a"}, {"name": "b"}]}
    audit_file = tmp_path / "audit.jsonl"
    out = bex.export_batch(spec, tmp_path / "out", audit_path=audit_file)

    import json
    events = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    replay = bex.replay_batchexport(events)
    assert replay["summary"]["total"] == out["summary"]["total"]
    assert replay["summary"]["all_ok"] == out["summary"]["all_ok"]

    det = bex.determinism_batchexport(spec, tmp_path / "plan", runs=3)
    assert det["deterministic"] is True
