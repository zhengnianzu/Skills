"""Validate a partial OBS baseline and local changes without importing submitted code."""
import hashlib
import argparse
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml


DEFAULT_ROOT = "work"
RULE_FIELDS = ("label_type", "label_description", "pass_description", "fail_description", "special_description")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", *args]).decode("utf-8")


def unique(pairs):
    obj = {}
    for key, val in pairs:
        require(isinstance(key, str) and key not in obj, f"重复或非字符串字段 {key!r}")
        obj[key] = val
    return obj


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)


def text(val):
    return isinstance(val, str) and bool(val.strip())


def newer(version, old):
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d%H%M")
    require(re.fullmatch("[0-9]{12}", version) and old < version <= now,
            f"版本 {version} 必须晚于 {old or '起始时间'} 且不晚于北京时间 {now}")
    datetime.strptime(version, "%Y%m%d%H%M")


def validate_spec(spec, entry):
    require(spec["entry"] == entry, f"入口必须为 {entry}")
    for key in ("source_rule", "source_file", *RULE_FIELDS[:-1]):
        require(text(spec.get(key)), f"{entry} 缺少 {key}")
    special = spec["special_description"]
    require(isinstance(special, dict) and set(special) <= {"skipped", "review", "not_applicable", "error"}
            and all(map(text, special.values())), f"{entry} 特殊状态说明无效")
    require(type(spec["requires_llm"]) is bool and type(spec["modify_messages"]) is bool,
            f"{entry} 模型和掩码权限须为布尔值")
    require(spec["scope"] in ("trajectory", "assistant_turn", "artifact")
            and (not spec["modify_messages"] or spec["scope"] == "assistant_turn"), f"{entry} scope 无效")
    inputs = spec["required_inputs"]
    require(isinstance(inputs, list) and inputs and all(map(text, inputs)), f"{entry} 输入声明无效")
    require(not {"pass_value", "fail_value", "label_mode"} & spec.keys(), f"{entry} 请直接返回 passed")


def ci_check(args):
    # Legacy CI executes this file alone via stdin. No storage or Git is needed by local validation.
    root = args.root.rstrip("/")
    require(root and not root.startswith(("/", ":", "-")) and "\\" not in root and not set(root.split("/")) & {"", ".", ".."}, "需要仓库相对路径")
    require(not git("rev-parse", "--show-prefix").strip(), "请在工作树根目录执行")
    base = git("rev-parse", "--verify", "--end-of-options", args.base + "^{commit}").strip()
    tree = git("rev-parse", "HEAD^{tree}").strip()
    changes = git("diff", "--no-renames", "--name-status", "-z", base, tree).split("\0")[:-1]
    paths = dict(zip(changes[1::2], changes[::2]))
    items = root + "/qa_item/"
    pipes = root + "/qa_pipeline/"
    meta = items + "metadata.json"
    paths = {
        path: status for path, status in paths.items()
        if path.startswith((items, pipes))
        and not path.startswith(items + "tests/")
        and path != items + "requirements.txt"
    }
    if not paths:
        return {"result": "无质检目录变更"}
    modes = git("ls-tree", "-r", "-z", tree, "--", items, pipes).split("\0")
    regular = {line.split("\t", 1)[1] for line in modes if line.startswith(("100644 ", "100755 "))}
    require(paths.keys() <= regular, "仅允许普通文件，禁止软链接和子模块")

    def read(rev, path):
        return git("show", f"{rev}:{path}")

    previous = git("ls-tree", "-r", "--name-only", "-z", base, "--", pipes).split("\0")
    return validate(root, base, tree, paths, previous, read)


def snapshot(root):
    root = Path(root)
    require(root.is_dir() and not root.is_symlink() and not root.is_junction(), f"无效目录 {root}")
    result = {}
    for path in root.rglob("*"):
        require(not path.is_symlink() and not path.is_junction(), f"禁止链接 {path}")
        if path.is_dir():
            continue
        require(path.is_file(), f"非普通文件 {path}")
        with path.open("rb") as stream:
            result[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def digest(files):
    return hashlib.sha256(canonical(files).encode()).hexdigest()


def check(args):
    if getattr(args, "ci", False):
        return ci_check(args)
    root = Path(args.root)
    before, after = snapshot(args.base), snapshot(root)
    require("qa_main.py" in before, "缺少验证入口 qa_main.py，请重新初始化")
    require(before.keys() <= after.keys(), "不能删除基线文件")
    paths = {k: "M" if k in before else "A" for k in after if before.get(k) != after[k]}
    base, tree = digest(before), digest(after)

    def read(rev, key):
        folder = Path(args.base) if rev == base else root
        return (folder / key).read_text(encoding="utf-8")

    previous = [k for k in before if k.startswith("qa_pipeline/")]
    result = validate("", base, tree, paths, previous, read)
    registry = json.loads(read(tree, "qa_item/metadata.json"), object_pairs_hook=unique)["items"]
    for pipeline in result["pipelines"]:
        for ref in pipeline["items"]:
            key, version = ref["id"], str(ref["version"])
            item = registry[key]
            entry = f"{item['name']}/{version}/check.py"
            require(re.fullmatch(r"[0-9]{12}", version), f"版本格式错误 {key}@{version}")
            datetime.strptime(version, "%Y%m%d%H%M")
            require(item["versions"][version]["entry"] == entry and "qa_item/" + entry in after,
                    f"{pipeline['file']} 引用的 {key}@{version} 入口不符或缺失，请核对并重新 prepare")
    result.update(root=str(root), hashes={k: after[k] for k in paths})
    return result


def validate(root, base, tree, paths, previous_files, read):
    prefix = root + "/" if root else ""
    items, pipes = prefix + "qa_item/", prefix + "qa_pipeline/"
    meta = items + "metadata.json"
    require(paths, "没有可提交的变更")
    for path, status in paths.items():
        require(path.startswith((items, pipes)) and status == ("M" if path == meta else "A"),
                f"禁止变更 {status} {path}")
        require(not re.search(r"(^|/)(\.env[^/]*|__pycache__|node_modules|\.git[^/]*)(/|$)|\.(pyc|pem|key)$", path),
                f"疑似密钥、缓存或依赖产物 {path}")
    before, after = [json.loads(read(ref, meta), object_pairs_hook=unique) for ref in (base, tree)]
    require(before.get("schema_version") == "2.0", "需要兼容 passed 协议的 metadata.json 2.0，请先核对目标目录")
    old, new = before.pop("items"), after.pop("items")
    require(canonical(before) == canonical(after) and old.keys() <= new.keys(), "禁止修改元信息根字段或删除 ID")
    added = {}
    names = set()
    for key, item in new.items():
        prior = old.get(key, {})
        name = item["name"]
        require(name not in names, f"质检项重名 {name}")
        names.add(name)
        if canonical(prior) == canonical(item):
            continue
        require(re.fullmatch("[a-z][a-z0-9_]*", key) and re.fullmatch("[A-Za-z0-9一-鿿]+", item["domain"])
                and name.startswith(item["domain"] + "-") and re.search("[一-鿿]", name.partition("-")[2])
                and not re.search(r"[/\\\x00-\x1f]", name), f"ID 或名称错误 {key} {name}")
        require(text(item["description"]) and text(item["category"]), f"{key} 缺少描述或分类")
        def fixed(obj):
            return canonical({k: v for k, v in obj.items() if k not in ("versions", "latest_version")})
        require(not prior or fixed(prior) == fixed(item), f"{key} 已有项基本信息不可改")
        previous, versions = prior.get("versions", {}), item["versions"]
        require(all(v in versions and canonical(versions[v]) == canonical(s) for v, s in previous.items()),
                f"{key} 旧版本元信息不可修改或删除")
        delta = sorted(versions.keys() - previous.keys())
        require(delta and item["latest_version"] == max(versions), f"{key} 须追加版本并更新 latest_version")
        last = max(previous, default="")
        for version in delta:
            newer(version, last)
            prefix = f"{name}/{version}/"
            entry = prefix + "check.py"
            validate_spec(versions[version], entry)
            require(items + entry in paths, f"缺少新增入口 {entry}")
            added[prefix] = {"id": key, "name": name, "version": version, "previous": last,
                             "change": "已有项新版本" if last else "新增项"}
            last = version

    require(meta not in paths or added, "只编排流水线时不能改动 metadata.json")
    latest = {}
    for path in previous_files:
        if path.endswith(".yaml"):
            folder, stem = path.rsplit("/", 1)
            latest[folder] = max(latest.get(folder, ""), stem[:-5])
    pipelines = []
    for path in sorted(paths):
        if path == meta:
            continue
        if path.startswith(items):
            parts = path[len(items):].split("/")
            require(len(parts) >= 3 and "/".join(parts[:2]) + "/" in added, f"越界或未登记的文件 {path}")
            if path.endswith(".py"):
                mod = ast.parse(read(tree, path), filename=path)
                if parts[2:] == ["check.py"]:
                    require(any(isinstance(fn, ast.FunctionDef) and fn.name == "check"
                                and len(fn.args.posonlyargs + fn.args.args) == 2 for fn in mod.body),
                            f"{path} 缺少 check(record, ctx)")
            continue
        match = re.fullmatch(r"([\w-][\w.-]*)/([0-9]{12})\.yaml", path[len(pipes):])
        require(match, f"流水线路径错误 {path}")
        name, version = match.groups()
        folder = pipes + name
        last = latest.get(folder, "")
        newer(version, last)
        data = yaml.load(read(tree, path), Loader)
        require(set(data) == {"name", "version", "items"} and data["name"] == name
                and str(data["version"]) == version and isinstance(data["items"], list) and data["items"],
                f"流水线名称、版本或列表错误 {path}")
        seen = set()
        for ref in data["items"]:
            key = ref["id"]
            require(key not in seen and key in new and str(ref["version"]) in new[key]["versions"]
                    and not set(ref) - {"id", "version", "params"} and isinstance(ref.get("params", {}), dict),
                    f"{path} 存在重复、无效引用或参数 {key}")
            seen.add(key)
        pipelines.append({"file": path[len(pipes):], "previous": last, "items": data["items"],
                          "change": "已有流水线新版本" if last else "新增流水线"})
        latest[folder] = version
    require(added or pipelines, "没有新增项或流水线")
    return {"base": base, "tree": tree, "root": root, "files": sorted(paths),
            "items": list(added.values()), "pipelines": pipelines}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="只读基线目录")
    parser.add_argument("--root")
    parser.add_argument("--ci", action="store_true", help=argparse.SUPPRESS)
    try:
        args = parser.parse_args()
        args.root = args.root or ("modules/03-trajectory-qa/qc_scripts" if args.ci else DEFAULT_ROOT)
        print(canonical(check(args)))
    except (ValueError, KeyError, TypeError, AttributeError, SyntaxError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        sys.exit(f"质检变更检查失败：{exc}")
