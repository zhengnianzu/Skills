"""Access the qa-submit OBS registry using the locally configured obsutil."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


DEFAULT_ROOT = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/c00845018/pipeline_runtime/v1/pipeline-runtime/qc_scripts/"


def obs_root(value):
    value = value.rstrip("/") + "/"
    if (not re.fullmatch(r"obs://[a-z0-9.-]+/(?:[^\\?#\s/]+/)*", value)
            or any(part in (".", "..") for part in value.split("/"))):
        raise ValueError("需要 obs://bucket/目录/ 格式的根路径")
    return value


def run(*args, capture=False, timeout=600):
    exe = shutil.which("obsutil")
    if not exe:
        raise SystemExit("请安装 obsutil 并加入 PATH：https://support.huaweicloud.com/intl/zh-cn/utiltg-obs/obs_11_0003.html")
    return subprocess.run([exe, *map(str, args)], check=True, timeout=timeout,
                          stdout=subprocess.PIPE if capture else sys.stderr,
                          stderr=subprocess.PIPE if capture else None).stdout


def safe_key(key):
    if (any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in key.split("/"))
            or re.search(r"[\\:%?#\x00-\x1f]", key)):
        raise ValueError(f"无效对象路径 {key}")
    return key


def files(root, prefix):
    root = obs_root(root)
    url = root + safe_key(prefix) + "/"
    output = run("ls", url, "-s", "-limit=10000", capture=True).decode("utf-8")
    keys = [line[len(root):] for line in output.splitlines()
            if line.startswith(url) and not line.endswith("/")]
    count = re.search(r"File number:\s*(\d+)", output)
    if not count or int(count[1]) != len(keys) or len(keys) >= 10000 or "Next marker" in output:
        raise ValueError(f"无法确认完整对象清单：{url}")
    return sorted(safe_key(k) for k in keys)


def latest(root, name):
    if not re.fullmatch(r"[\w-][\w.-]*", name):
        raise ValueError(f"流水线名称错误 {name}")
    prefix = "qa_pipeline/" + name
    return max((k for k in files(root, prefix) if re.fullmatch(r"\d{12}\.yaml", k[len(prefix)+1:])), default=None)


def read_object(url):
    with TemporaryDirectory() as tmp:
        file = Path(tmp) / "object"
        run("cp", url, file)
        return file.read_bytes()


def upload(root, key, data):
    if not safe_key(key).startswith(("qa_item/", "qa_pipeline/")):
        raise ValueError(f"禁止写入该 OBS 路径：{key}")
    url = obs_root(root) + key
    with TemporaryDirectory() as tmp:
        file = Path(tmp) / "object"
        file.write_bytes(data)
        run("cp", file, url)
    if read_object(url) != data:
        raise SystemExit(f"回读不一致，请停止并核对 {url}")
    print(f"已上传并核对 {url}", flush=True)


META = "qa_item/metadata.json"


def check_access(root):
    root = obs_root(root)
    bucket = "/".join(root.split("/")[:3]) + "/"
    for command in (("ls", bucket, "-d"), ("stat", root + META), ("stat", root + "qa_main.py")):
        try:
            run(*command, capture=True, timeout=45)
        except subprocess.TimeoutExpired:
            raise SystemExit(f"连接 {command[1]} 超时，请先检查网络、代理及端点。") from None
        except subprocess.CalledProcessError as exc:
            # Never echo raw diagnostics: they can include account or request details.
            error = ((exc.stdout or b"") + b" " + (exc.stderr or b"")).decode(errors="replace").lower()
            if re.search(r"timeout|timed out|dial tcp|no such host|proxy|certificate|connection reset|tls", error):
                hint = "请先检查网络、代理、证书和端点，不要重配凭据。"
            elif re.search(r"invalidaccesskey|signaturedoesnotmatch|invalidtoken|expiredtoken|invalidsecurity|"
                           r"unauthorized|invalid ak|ak/sk|please set ak|access key|secret key|not configured|"
                           r"config.*(?:invalid|empty|missing)|\b401\b", error):
                hint = ("请用户参考内部文档完成本机 OBS 配置后重试，不要在聊天中发送密钥："
                        "https://clouddocs.huawei.com/wapp/share/703eef53-5ba9-4898-a806-baa2ca04655c")
            elif re.search(r"nosuchkey|nosuchbucket|not found|\b404\b", error):
                hint = "请核对桶、--obs-root 路径和基线文件。"
            elif re.search(r"accessdenied|forbidden|\b403\b", error):
                hint = "请先核对目标桶和路径的访问权限，403 不一定是凭据失效。"
            else:
                hint = "请核对 obsutil 版本、端点和本机配置，排查后重新执行 check。"
            raise SystemExit(f"OBS 检查失败：{command[1]}。{hint}") from None
    print(f"OBS 检查通过：{root}（可列桶、可查询基线文件，未测试写权限）")


def prepare(args):
    """Populate a partial baseline and an editable copy; never replace a local draft."""
    from validate_changes import Loader, require, snapshot, unique, yaml

    root, base, work = args.obs_root, args.dest / "base", args.dest / "work"
    if args.action == "init":
        args.dest.mkdir(parents=True, exist_ok=False)
        base.mkdir()
        work.mkdir()
        (args.dest / "target.txt").write_text(root, encoding="utf-8")
    require((args.dest / "target.txt").read_text(encoding="utf-8") == root, "OBS 目标不同，请新建工作目录")
    original, draft = snapshot(base), snapshot(work)
    require(all(k == META or draft.get(k) == h for k, h in original.items()), "不能修改已下载的历史文件")

    def fetch(key):
        safe_key(key)
        if (base / key).exists():
            return
        data = read_object(root + key)
        for folder in (work, base):
            path = folder / key
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
        print(f"已下载 {key}", file=sys.stderr)

    fetch(META)
    fetch("qa_main.py")
    items = json.loads((base / META).read_text(encoding="utf-8"), object_pairs_hook=unique)["items"]
    refs = set()
    for token in args.item:
        key, _, version = token.partition("@")
        version = version or items[key]["latest_version"]
        require(version in items[key]["versions"], f"没有已登记版本 {key}@{version}")
        refs.add((key, version))
    pending = [work / k for k in draft.keys() - original.keys() if k.startswith("qa_pipeline/") and k.endswith(".yaml")]
    names = set(args.pipeline) | {p.parent.name for p in pending}
    versions = {}
    for name in sorted(names):
        key = latest(root, name)
        versions[name] = key
        if key:
            fetch(key)
            if name in args.pipeline:
                pending.append(work / key)
    for path in pending:
        for ref in yaml.load(path.read_text(encoding="utf-8"), Loader)["items"]:
            refs.add((ref["id"], str(ref["version"])))
    for key, version in sorted(refs):
        if version not in items.get(key, {}).get("versions", {}):
            continue  # A new version is authored locally and checked by validate_changes.
        name = items[key]["name"]
        require("/" not in name and re.fullmatch(r"\d{12}", version), "非法质检项目录")
        prefix = f"qa_item/{name}/{version}"
        keys = files(root, prefix)
        require(prefix + "/check.py" in keys, f"缺少入口 {prefix}")
        for obj in keys:
            fetch(obj)
    if args.action == "prepare":
        state = {"root": root, "versions": versions, "baseline": snapshot(base),
                 "pipelines": {k: h for k, h in snapshot(work).items() if k.startswith("qa_pipeline/")}}
        (args.dest / "prepared.json").write_text(json.dumps(state), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--obs-root", type=obs_root, default=DEFAULT_ROOT)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check")
    for action in ("init", "prepare"):
        command = commands.add_parser(action)
        command.add_argument("dest", type=Path)
        command.add_argument("--pipeline", action="append", default=[], help="流水线名称，可重复")
        command.add_argument("--item", action="append", default=[], help="ID 或 ID@版本，可重复")
    commands.add_parser("download").add_argument("key")
    commands.choices["download"].add_argument("dest", type=Path)
    commands.add_parser("read").add_argument("key")
    args = parser.parse_args()
    if args.action == "check":
        check_access(args.obs_root)
    elif args.action in ("init", "prepare"):
        prepare(args)
    else:
        data = read_object(args.obs_root + safe_key(args.key))
        if args.action == "download":
            with args.dest.open("xb") as stream:
                stream.write(data)
        else:
            sys.stdout.buffer.write(data)
