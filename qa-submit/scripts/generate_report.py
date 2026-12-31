"""Render a review packet for a validated change. Publish only with explicit approval and a matching report digest."""
import argparse
import hashlib
import json
from pathlib import Path

import obs_storage

from validate_changes import DEFAULT_ROOT, RULE_FIELDS, Loader, canonical, check, digest as fingerprint, snapshot, require, text, unique, yaml


def load(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def describe_calls(logs, lines):
    measured = set()
    if any(log.get("model_calls") for log in logs):
        lines.append("\n## 模型请求次数（本地模拟，每轮合计）")
        for index, log in enumerate(logs, 1):
            for group, entry in log.get("model_calls", {}).items():
                actual = entry["actual"]
                require(log["model"] == "mock" and type(actual) is int and actual >= 0
                        and actual == entry["expected"] and actual <= entry.get("baseline", actual),
                        f"{group} 请求次数验证失败")
                lines.append(f"- 第 {index} 轮（{log['records']} 条）{group}，涉及 {', '.join(entry['items'])}，"
                             f"原脚本 {entry.get('baseline', '无实测基线')}，预期 {entry['expected']}，实测 {actual}")
                if actual:
                    for token in log["checked"]:
                        name, status, _ = token.split("/", 2)
                        if status == "success" and name.split("@")[0] in entry["items"]:
                            measured.add(name)
    return measured


def render(args):
    changes = check(args)
    tree = changes["tree"]
    root = Path(changes["root"])
    items = load(root / "qa_item/metadata.json")["items"]
    facts = load(args.facts) if args.facts else {}
    remote = obs_storage.obs_root(args.obs_root)
    base = Path(args.base)
    state = load(base.parent / "prepared.json")
    require(state["root"] == remote and fingerprint(state["baseline"]) == changes["base"],
            "目标或基线变化，请重新准备并验证")
    pipelines = {k: h for k, h in snapshot(root).items() if k.startswith("qa_pipeline/")}
    require(pipelines == state["pipelines"], "流水线已变化，请重新 prepare 并验证")
    for pipeline in changes["pipelines"]:
        name = pipeline["file"].split("/")[0]
        require(name in state["versions"], f"请先 prepare 流水线 {name}")
    logs = [load(path) for path in args.evidence]
    require(all(log["tree"] == tree and log["records"] and log["checked"] for log in logs), "需要当前快照的验证结果")
    lines = ["# 质检变更确认", f"OBS 目标 {remote}（qa_item/、qa_pipeline/）",
             f"基线 {changes['base']}，SHA-256 快照 {tree}", f"变更 {len(changes['files'])} 个文件，未删除文件或改动历史版本。"]
    lines.append("入口规则：未配置模型或当前行已有 passed=false 时跳过后续模型项。单项 error 不触发跳过，整题按执行错误处理。")
    measured = describe_calls(logs, lines)
    missing = []

    def describe(key, version, context="", params=None):
        item = items[key]
        spec = item["versions"][version]
        token = f"{key}@{version}"
        lines.append(f"- {item['name']}（{token}），模型 {spec['requires_llm']}，掩码 {spec['modify_messages']}")
        lines.append(f"  功能 {item['description']}，参数 {canonical(params or {})}")
        if params:
            lines.append("  默认判定")
            for field in RULE_FIELDS[2:]:
                val = spec.get(field, facts.get(token, {}).get(field))
                if not (isinstance(val, dict) if field == "special_description" else text(val)):
                    missing.append(f"{token} → {field}")
                lines.append(f"  {field} {canonical(val)}")
            lines.append("  本流水线实际判定")
        for field, title in zip(RULE_FIELDS, ("类型", "标签含义及取值", "通过", "不通过", "特殊状态")):
            val = spec.get(field)
            scope = token
            if params and field in RULE_FIELDS[2:]:
                scope = f"{context}#{token}"
                val = facts.get(scope, {}).get(field)
            elif val is None:
                val = facts.get(scope, {}).get(field)
            if not (isinstance(val, dict) if field == "special_description" else text(val)):
                missing.append(f"{scope} → {field}")
                val = "待核实"
            lines.append(f"  {title} {canonical(val)}")

    for item in changes["items"]:
        key, version, last = item["id"], item["version"], item["previous"]
        prefix = f"{key}@{version}/success/"
        require(any(k.startswith(prefix) for log in logs for k in log["checked"]),
                f"{key}@{version} 缺少正常判定验证，跳过不能替代功能验证")
        lines.append(f"\n## {item['change']} {key} {last or '无'} → {version}")
        if items[key]["versions"][version]["requires_llm"]:
            require(f"{key}@{version}" in measured, f"{key}@{version} 缺少模拟请求计数和正常判定，请提供带计数的验证")
        if last:
            lines.append("原版本默认规则")
            describe(key, last)
        lines.append("新版本默认规则")
        describe(key, version)

    for pipeline in changes["pipelines"]:
        file = pipeline["file"]
        runs = [log for log in logs if file in log["pipelines"]]
        require(runs, f"缺少流水线验证 {file}")
        for ref in pipeline["items"]:
            token = f"{ref['id']}@{ref['version']}"
            require(any(k.startswith(token + "/") and count > 0
                        for log in runs for k, count in log["checked"].items()),
                    f"{file} 缺少 {token} 的逐项预期验证")
        name = file.split("/")[0]
        last = pipeline["previous"]
        lines.append(f"\n## {pipeline['change']} {file}，上一版本 {last or '无'}")
        if last:
            prior = root / "qa_pipeline" / name / f"{last}.yaml"
            previous = yaml.load(prior.read_text(encoding="utf-8"), Loader)["items"]
            lines.append("原有顺序、版本和参数 " + canonical(previous))
        lines.append("本次顺序和实际生效规则")
        for ref in pipeline["items"]:
            describe(ref["id"], str(ref["version"]), file, ref.get("params"))

    lines.extend(["\n## 本地验证", *(canonical(log) for log in logs), "\n## 文件清单", *changes["files"]])
    if missing:
        lines.extend(["\n## 信息不全，禁止提交。核实后补充 facts 文件", *sorted(set(missing))])
        print("\n".join(lines))
        raise SystemExit(1)
    report = "\n".join(lines)
    digest = hashlib.sha256(report.encode()).hexdigest()
    print(report)
    print(f"\n确认摘要 {digest}")
    if args.publish:
        require(args.confirmed, "上传需要明确确认的摘要")
    if args.confirmed:
        require(digest == args.confirmed, "确认内容已变化，重新展示报告并取得确认")
    else:
        print("请确认是否上传以上变更到 OBS？")
    if args.publish:
        publish(remote, changes, state)


def publish(remote, changes, state):
    base = state["baseline"]
    root = Path(changes["root"])
    meta = obs_storage.META
    keys = changes["files"]
    for key in keys:
        require(obs_storage.safe_key(key).startswith(("qa_item/", "qa_pipeline/")), f"越界：{key}")
    for name, previous in state["versions"].items():
        require(obs_storage.latest(remote, name) == previous, f"流水线已变化：{name}")
    for item in changes["items"]:
        prefix = f"qa_item/{item['name']}/{item['version']}"
        require(not obs_storage.files(remote, prefix), f"目标版本已存在：{prefix}")

    def verify(key):
        data = obs_storage.read_object(remote + key)
        require(hashlib.sha256(data).hexdigest() == base[key], f"OBS 基线变化：{key}")

    prefixes = {"/".join(k.split("/")[:3]) for k in base if k.startswith("qa_item/") and k != meta}
    for prefix in prefixes:
        expected = sorted(k for k in base if k.startswith(prefix + "/"))
        require(obs_storage.files(remote, prefix) == expected, f"版本文件清单已变化：{prefix}")
    for key in base:
        verify(key)
    require(fingerprint(snapshot(root)) == changes["tree"], "工作目录已变化")
    for key in sorted(keys, key=lambda k: (k.startswith("qa_pipeline/"), k == meta, k)):
        if key == meta:
            verify(meta)
        data = (root / key).read_bytes()
        require(hashlib.sha256(data).hexdigest() == changes["hashes"][key], f"文件已变化：{key}")
        obs_storage.upload(remote, key, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--obs-root", default=obs_storage.DEFAULT_ROOT, help="OBS qc_scripts 根目录")
    parser.add_argument("--facts", type=Path)
    parser.add_argument("--evidence", type=Path, action="append", required=True)
    parser.add_argument("--confirmed", help="用户明确确认后的原报告 SHA-256，必须与当前报告相同")
    parser.add_argument("--publish", action="store_true", help="只在提交人已明确确认本报告后上传到 OBS")
    render(parser.parse_args())
