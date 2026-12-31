"""Run reviewed local checks on synthetic rows. No real model credentials are inherited."""
import argparse
from collections import Counter
from copy import deepcopy
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from validate_changes import DEFAULT_ROOT, Loader, canonical, digest, snapshot, require, unique, yaml


def ids(obj, path=()):
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key.lower() in ("uuid", "traj_uuid", "source_traj_uuid"):
                yield path + (key,), val
            else:
                yield from ids(val, path + (key,))
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from ids(val, path + (i,))


def rows(path):
    with path.open(encoding="utf-8-sig") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def call_plan(args, models):
    """A dedicated mock appends one non-sensitive group ID per received request."""
    if args.call_plan is None and args.call_log is None:
        return {}
    require(args.mock_url and args.call_plan and args.call_log,
            "调用计数需要 --mock-url、--call-plan 和 --call-log")
    require(args.call_log.is_file() and not args.call_log.stat().st_size, "请为本轮模拟准备空计数文件")
    groups = json.loads(args.call_plan.read_text(encoding="utf-8"), object_pairs_hook=unique)
    require(isinstance(groups, dict) and groups, "需要非空调用计划")
    covered = set()
    for group, entry in groups.items():
        require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", group) and isinstance(entry, dict)
                and {"items", "expected"} <= entry.keys() <= {"items", "expected", "baseline"},
                "调用组名称或字段不合法")
        keys = entry["items"]
        require(isinstance(keys, list) and keys and all(isinstance(k, str) and k in models for k in keys)
                and len(keys) == len(set(keys)), f"{group} 只能引用本轮模型项且不能重复")
        covered.update(keys)
        expected = entry["expected"]
        baseline = entry.get("baseline", expected)
        require(type(expected) is int and type(baseline) is int and 0 <= expected <= baseline,
                f"{group} 预期请求数无效或高于原脚本，请核对拆分方式")
    require(covered == models, "调用计划须覆盖本轮所有模型项")
    return groups


def check_calls(path, groups):
    counts = Counter(path.read_text(encoding="utf-8").splitlines())
    require(counts.keys() <= groups.keys(), "模拟服务记录了未知调用组，请核对请求")
    for group, entry in groups.items():
        actual = counts[group]
        require(actual == entry["expected"], f"{group} 模型请求次数不符，预期 {entry['expected']}，实际 {actual}")
        entry["actual"] = actual


def validate(args, out):
    root = args.root.resolve()
    registry = json.loads((root / "qa_item/metadata.json").read_text(encoding="utf-8"))["items"]
    plan, configs = {}, []
    cmd = [sys.executable, "-B", str(root / "qa_main.py"), "--input", str(args.input.resolve()), "--output-dir", str(out)]
    for path in args.pipeline:
        path = path.resolve()
        cmd.extend(["--pipeline", str(path)])
        if path.is_relative_to(root / "qa_pipeline"):
            configs.append(path.relative_to(root / "qa_pipeline").as_posix())
        for ref in yaml.load(path.read_text(encoding="utf-8"), Loader)["items"]:
            key = ref["id"]
            target = (str(ref["version"]), ref.get("params", {}))
            require(plan.setdefault(key, target) == target, f"组合流水线版本或参数冲突 {key}")
    for name in ("workspace", "task_map"):
        path = getattr(args, name)
        if path:
            cmd.extend(["--" + name.replace("_", "-"), str(path.resolve())])
    env = {k: v for k, v in os.environ.items() if k in
           ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR", "VIRTUAL_ENV")}
    env.update(HOME=str(out), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    if args.mock_url:
        url = urlsplit(args.mock_url)
        require(url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"} and not url.username, "仅允许本地模拟服务")
        env.update(QC_JUDGE_BASE_URL=args.mock_url, QC_JUDGE_API_KEY="local-mock", QC_JUDGE_MODEL="mock")
    source, expected = rows(args.input), rows(args.expected)
    require(source and len(source) == len(expected), "样本与预期结果应非空且逐行对应")
    models = {k for k, (version, _) in plan.items() if registry[k]["versions"][version]["requires_llm"]}
    groups = call_plan(args, models)
    subprocess.run(cmd, cwd=out, env=env, check=True, timeout=args.timeout, stdout=sys.stderr)
    if groups:
        check_calls(args.call_log, groups)
    results = rows(out / "qa_trajectory.jsonl")
    require(len(results) == len(source), "行数变化")
    counts = {key: Counter() for key in plan}
    decisions, covered = Counter(), Counter()
    order = sorted(plan, key=lambda k: registry[k]["versions"][plan[k][0]]["requires_llm"])
    for number, (row, result, wants) in enumerate(zip(source, results, expected), 1):
        require(dict(ids(row)) == dict(ids(result)), f"第 {number} 行 UUID 变化")
        require(wants and wants.keys() <= plan.keys(), f"第 {number} 行预期 ID 无效")
        qa = result["meta_info"]["unique_info"]["qa"]
        before = row.get("meta_info") or {}
        old_qa = (before.get("unique_info") or {}).get("qa") or {}
        require(all(key in qa and canonical(qa[key]) == canonical(val) for key, val in old_qa.items()
                    if key not in plan), f"第 {number} 行覆盖已有质检项")
        messages = deepcopy(row["messages"])
        blocked, mask, statuses = False, False, []
        for key in order:
            version = plan[key][0]
            spec = registry[key]["versions"][version]
            actual = qa[key]
            status, passed = actual["status"], actual["passed"]
            where = f"行 {number} {key}"
            require(actual["version"] == version and actual["name"] == registry[key]["name"] and "label" in actual,
                    f"{where} 结果标识有误")
            require((status == "success" and type(passed) is bool) or
                    (status in ("skipped", "not_applicable", "review") and passed is None), f"{where} 判定状态错误")
            if spec["requires_llm"] and (blocked or not args.mock_url):
                require(status == "skipped", f"{where} 模型项未跳过")
            if key in wants:
                want = wants[key]
                require({"label", "passed", "status"} <= want.keys() and
                        all(k in actual and canonical(actual[k]) == canonical(v) for k, v in want.items()),
                        f"{where} 与预期标签、结论、状态或证据不符")
                covered[f"{key}@{version}/{status}/{passed}"] += 1
            if spec["modify_messages"] and passed is True:
                mask = True
                for index in actual["masked_message_indices"]:
                    require(type(index) is int and 0 <= index < len(messages)
                            and messages[index]["role"] == "assistant", f"{where} 掩码越界")
                    messages[index]["weight"] = 0
            blocked |= passed is False
            outcome = status if passed is None else ("pass" if passed else "fail")
            counts[key][outcome] += 1
            statuses.append(outcome)
        if mask:
            for msg in messages:
                if msg["role"] == "assistant" and msg.get("weight") is None:
                    msg["weight"] = 1
        require(canonical(messages) == canonical(result["messages"]), f"第 {number} 行消息或权重不符")
        decisions["fail" if blocked else "review" if "review" in statuses else "pass"] += 1
    summary = json.loads((out / "qa/summary.json").read_text(encoding="utf-8"))
    require(summary["records"] == len(source) and summary["items"] == counts and summary["decisions"] == decisions,
            "汇总与逐行结果不符")
    return {"model_calls": groups, "pipelines": configs, "records": len(source), "decisions": decisions, "checked": covered,
            "model": "mock" if args.mock_url else "disabled"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(DEFAULT_ROOT))
    parser.add_argument("--pipeline", type=Path, action="append", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--expected", type=Path, required=True)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--task-map", type=Path)
    parser.add_argument("--mock-url")
    parser.add_argument("--call-plan", type=Path, help="模拟请求分组、涉及的质检项及本轮预期总次数 JSON")
    parser.add_argument("--call-log", type=Path, help="模拟服务专用空文件，每次请求追加一行组名")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    tree = digest(snapshot(args.root))
    with TemporaryDirectory(prefix="qa-validation-") as folder:
        evidence = validate(args, Path(folder))
    require(tree == digest(snapshot(args.root)), "验证期间文件发生变化")
    print(canonical(dict(evidence, tree=tree)))
