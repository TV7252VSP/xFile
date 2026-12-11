#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
xFile a-Shell uploader — iPhone 大文件分片上传（a-Shell 版）

轻量化设计：单个 Python 文件，只用标准库（urllib / hashlib /
json / os / sys / argparse / time），不装任何包，不调用外部命令
（不用 split / curl）。按 Task-wide 连续字节流、50 MiB 一片读盘，
内存峰值约一片大小，永远不整文件读入。

协议：xFile Task API v3（与 Scriptable v9 / v10 客户端相同），
走 Cloudflare（base URL 默认 https://example.com），
每片 50 MiB < 100 MB，不触 Cloudflare 单请求上限。
  POST {base}/api/tasks                     建 Task
  PUT  {base}/api/tasks/{id}/chunks/{i}     一片 50 MiB，带 X-Chunk-SHA256
  POST {base}/api/tasks/{id}/complete       组装 + 原子发布

用法（在 a-Shell 里）：
  python3 xfile-ashell-upload.py <文件1> [文件2 ...] [选项]

配置（推荐：全部由快捷指令传进来，不用配置文件）：
  快捷指令每次传 --device-name、--auth；--device-id 可不传：
    --device-id：设备的 UUID。不传时手机按标准生成一个 v4 UUID，
      存在 ~/Documents/xfile-device-id 里，以后每次沿用，不用你管。
      生成的是新设备（与原来那个 UUID 不是同一个）；想进原来那个
      文件夹（MyPhone），得把原来的 UUID 找回来再传 --device-id。
    --device-name：取自“获取设备详情 → 设备名称”
      （手机当前的名字，换手机自动跟着变）
    --auth：Basic 认证头（"Basic <base64>"），快捷指令里放一个
      文本动作存它（贴一次就行；用户名密码是你自己的）。
      也可以直接传 --username 用户名 --password 密码，不用自己算
      base64，脚本会拼成 Basic 头（--auth 优先）。
  --base-url 缺省为 https://example.com，不用传。
  device_name 不传时，服务器沿用登记的名字。
  也可以用配置文件（~/.xfile-ashell.json，没有时也试
  ~/Documents/xfile-ashell.json），命令行优先于配置文件。

断点续传：--task-id <id> 可续传一个已建好的 Task
（先 GET Task 看哪些片已收到，只传没收到的片）。
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid

VERSION = "1.0"
CHUNK_SIZE_BYTES = 50 * 1024 * 1024  # 50 MiB，服务端固定，不可改
TASK_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB，Task 总量上限
HTTP_MAX_REQUEST_BYTES = 100_000_000  # 单请求上限（Cloudflare 100 MB）
JSON_TIMEOUT_SECONDS = 30
CHUNK_TIMEOUT_SECONDS = 600
MAX_CHUNK_ATTEMPTS = 3
READ_BLOCK_BYTES = 1024 * 1024  # 读盘块大小 1 MiB
DEFAULT_BASE_URL = "https://example.com"
DEFAULT_CONFIG_PATH = os.path.expanduser("~/.xfile-ashell.json")

# Cloudflare Browser Integrity Check 会拦截 Python-urllib 的默认 UA
#（403 error code: 1010），所以用一个 iPhone Safari 的 UA，
# 让请求看起来像浏览器。只改 UA，不改别的。
USER_AGENT = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
              "Mobile/15E148 Safari/604.1")

# iOS UUID（与服务端 validate_device_identity 一致；大小写均可，统一小写）
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# 不重试的状态码：重试也治不好（请求本身有问题）
NO_RETRY_STATUS = {400, 404, 409, 410, 413, 422}


class UploadError(Exception):
    """用户可见的上传失败（消息直接进报告，不带堆栈）。"""


def log(msg):
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


class LiveLines(list):
    """边记边打：append 时既存下来（写结果文件用），又立刻输出到终端，
    上传中就能实时看到进度，而不是等全部完事儿才一下子全出来。"""
    def append(self, msg):
        super().append(msg)
        log(msg)


def result_file_path():
    """通知用的结果文件（Documents 里，捷径读它来显示通知）。"""
    return os.path.join(os.path.expanduser("~/Documents"),
                        "xfile-last-result.txt")


def fmt_size(n):
    """字节数 → 人能读的大小，如 3.10 MB、903.3 KB、888 字节。"""
    if n >= 1024 * 1024:
        return "%.2f MB" % (n / (1024 * 1024))
    if n >= 1024:
        return "%.1f KB" % (n / 1024)
    return "%d 字节" % n


def write_result_file(result_lines):
    """把精简结果写进文件（只写结果文件用的内容，终端实时输出不动）。"""
    try:
        path = result_file_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for line in result_lines:
                f.write(line + "\n")
    except Exception:
        pass


def device_id_file_path():
    """存设备 UUID 的文件（a-Shell 的 Documents 里，看得见、能备份）。"""
    return os.path.join(os.path.expanduser("~/Documents"), "xfile-device-id")


def get_or_create_device_id():
    """取已存的 UUID；没有就按标准生成一个 v4 UUID 存起来再用。

    返回 (device_id, path, is_new)。UUID 是随机生成的，只生成一次，
    之后每次都读这个文件，所以身份稳定。注意：新生成的 UUID 是个
    新设备（与原来那个 UUID 不是同一个），新传的文件会进新设备的
    文件夹；想进原来那个文件夹，得把原来的 UUID 找回来再传
    --device-id。
    """
    path = device_id_file_path()
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                value = f.read().strip()
            if UUID_RE.match(value):
                return value.lower(), path, False
    except Exception:
        pass
    new_id = str(uuid.uuid4())
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_id + "\n")
    except Exception as exc:
        raise UploadError("无法保存新生成的设备 UUID（%s）：%s" % (path, exc))
    return new_id, path, True


def load_config(config_path, args):
    """配置文件 + 命令行，命令行优先。返回 dict。"""
    cfg = {}
    if config_path and os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg = data
            else:
                raise UploadError("配置文件不是 JSON 对象：%s" % config_path)
        except UploadError:
            raise
        except Exception as exc:
            raise UploadError("配置文件读不出来：%s（%s）" % (config_path, exc))
    out = {
        "base_url": (args.base_url or cfg.get("base_url") or DEFAULT_BASE_URL),
        "auth": (args.auth or cfg.get("auth") or ""),
        "device_id": (args.device_id or cfg.get("device_id") or ""),
        "device_name": (args.device_name or cfg.get("device_name") or ""),
    }
    out["base_url"] = str(out["base_url"]).strip().rstrip("/")
    out["auth"] = str(out["auth"]).strip()
    out["device_id"] = str(out["device_id"]).strip()
    out["device_name"] = str(out["device_name"]).strip()
    if not out["base_url"]:
        raise UploadError("未配置服务器地址（--base-url 或配置文件 base_url）。")
    if not out["auth"]:
        # 没给 --auth：用用户名密码现算（不用自己拼 base64）。
        username = str(args.username or cfg.get("username") or "").strip()
        password = str(args.password or cfg.get("password") or "")
        if username and password:
            token = base64.b64encode(
                ("%s:%s" % (username, password)).encode("utf-8")).decode("ascii")
            out["auth"] = "Basic " + token
    if not out["auth"]:
        raise UploadError("未配置认证（--auth，或 --username/--password）。")
    if not out["device_id"]:
        # 没给 device_id：按标准生成一个 v4 UUID 存起来再用。
        # 这是新设备（与原来那个 UUID 不是同一个）；想进原来那个
        # 文件夹，得把原来的 UUID 找回来再传 --device-id。
        new_id, id_path, is_new = get_or_create_device_id()
        out["device_id"] = new_id
        out["_device_id_generated"] = is_new
        out["_device_id_file"] = id_path
    elif not UUID_RE.match(out["device_id"]):
        raise UploadError(
            "device_id 不是有效的 UUID。")
    out["device_id"] = out["device_id"].lower()
    # device_name 不写死：缺省时不发给服务器，服务器沿用登记的名字
    #（已登记的设备保持原名；新设备用默认名“未命名设备”）。
    # 正确做法是快捷指令每次传 --device-name（取自“获取设备详情 →
    # 设备名称”，即手机当前的名字），换手机自动跟着变。
    return out


def http_request(method, url, headers, body, timeout):
    """发一次 HTTP 请求。返回 (status, text)。网络错抛 URLError。"""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", USER_AGENT)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        # HTTPError 自带状态码和 body，照常返回给调用方按状态码处理
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return exc.code, text


def parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def server_error_text(text):
    data = parse_json(text)
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        return data["error"]
    return (text or "").strip()[:200]


def collect_files(paths):
    """只取元数据（不读文件内容）。返回 (files, skipped)。"""
    files, skipped = [], []
    for i, path in enumerate(paths):
        try:
            size = os.path.getsize(path)
            if not os.path.isfile(path):
                raise OSError("不是文件")
            name = os.path.basename(path)
            if not name:
                raise OSError("文件名为空")
            files.append({"name": name, "path": path, "size": size})
        except Exception as exc:
            skipped.append({"index": i + 1, "path": path,
                            "reason": str(exc) or "无法读取"})
    return files, skipped


def apply_task_cap(files, task_max_bytes):
    """总量超限时从末尾整文件移除（不截断）。返回 (kept, dropped_names)。"""
    total = sum(f["size"] for f in files)
    kept = list(files)
    dropped = []
    while total > task_max_bytes and kept:
        removed = kept.pop()
        dropped.append(removed["name"])
        total -= removed["size"]
    return kept, dropped, total


def assign_offsets(files):
    total = 0
    for f in files:
        f["offset"] = total
        total += f["size"]
    return total


def read_chunk(files, chunk_start, chunk_end):
    """读 Task-wide [chunk_start, chunk_end) 字节（可跨文件边界）。

    每次只读 1 MiB 块，边读边算 SHA-256；返回 (bytes, sha256_hex)。
    内存峰值约一片大小（≤50 MiB），永远不整文件读入。
    """
    digest = hashlib.sha256()
    buf = bytearray()
    for f in files:
        file_start = f["offset"]
        file_end = file_start + f["size"]
        start = max(chunk_start, file_start)
        end = min(chunk_end, file_end)
        if start >= end:
            continue
        need = end - start
        with open(f["path"], "rb") as src:
            src.seek(start - file_start)
            while need > 0:
                block = src.read(min(READ_BLOCK_BYTES, need))
                if not block:
                    raise UploadError(
                        "读文件时提前结束：%s（需要 %d 字节）" % (f["name"], need))
                digest.update(block)
                buf += block
                need -= len(block)
    if len(buf) != chunk_end - chunk_start:
        raise UploadError("切片字节数不对：应为 %d，实际 %d"
                          % (chunk_end - chunk_start, len(buf)))
    return buf, digest.hexdigest()


def create_task(cfg, files, total):
    url = cfg["base_url"] + "/api/tasks"
    headers = {"Content-Type": "application/json",
               "Authorization": cfg["auth"]}
    body = {"files": [{"name": f["name"], "size": f["size"]} for f in files],
            "device_id": cfg["device_id"], "device_kind": "ios"}
    if cfg["device_name"]:
        body["device_name"] = cfg["device_name"]
    status, text = http_request("POST", url, headers,
                                json.dumps(body).encode("utf-8"),
                                JSON_TIMEOUT_SECONDS)
    if status == 401:
        raise UploadError("服务器返回 401：认证不对。请检查配置文件里的 auth。")
    if status != 201:
        raise UploadError("创建 Task 失败（HTTP %d）：%s"
                          % (status, server_error_text(text)))
    data = parse_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("task"), dict):
        raise UploadError("创建 Task 返回异常：服务器响应无法解析。")
    task = data["task"]
    if not isinstance(task.get("id"), str):
        raise UploadError("创建 Task 返回异常：缺少 task id。")
    server_chunk = data.get("chunk_size_bytes")
    if server_chunk != CHUNK_SIZE_BYTES:
        raise UploadError("服务器切片大小（%s）与本脚本（%d）不一致，已停止。"
                          % (server_chunk, CHUNK_SIZE_BYTES))
    chunks = task.get("chunks")
    if not isinstance(chunks, list):
        raise UploadError("创建 Task 返回异常：缺少 chunks。")
    expected = (total + CHUNK_SIZE_BYTES - 1) // CHUNK_SIZE_BYTES if total else 0
    if len(chunks) != expected:
        raise UploadError("服务器 Chunk 数量（%d）与本地计算（%d）不一致，已停止。"
                          % (len(chunks), expected))
    return task


def get_task(cfg, task_id):
    url = cfg["base_url"] + "/api/tasks/" + task_id
    headers = {"Authorization": cfg["auth"]}
    status, text = http_request("GET", url, headers, None, JSON_TIMEOUT_SECONDS)
    if status == 401:
        raise UploadError("服务器返回 401：认证不对。请检查配置文件里的 auth。")
    if status != 200:
        raise UploadError("读取 Task 失败（HTTP %d）：%s"
                          % (status, server_error_text(text)))
    data = parse_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("task"), dict):
        raise UploadError("读取 Task 返回异常：服务器响应无法解析。")
    return data["task"]


def upload_chunk(cfg, task_id, chunk_index, chunk_bytes, chunk_sha):
    """传一片，失败重试 ≤3 次（仅网络错 / 5xx / 429）。返回 True。"""
    url = (cfg["base_url"] + "/api/tasks/" + task_id +
           "/chunks/" + str(chunk_index))
    headers = {"Content-Type": "application/octet-stream",
               "X-Chunk-SHA256": chunk_sha,
               "Authorization": cfg["auth"]}
    last_status, last_error = 0, ""
    for attempt in range(1, MAX_CHUNK_ATTEMPTS + 1):
        try:
            status, text = http_request("PUT", url, headers, chunk_bytes,
                                        CHUNK_TIMEOUT_SECONDS)
        except Exception as exc:
            last_status, last_error = 0, str(exc) or "网络错误"
            if attempt == MAX_CHUNK_ATTEMPTS:
                break
            time.sleep(1)
            continue
        last_status = status
        if status in (200, 201):
            return True
        if status in NO_RETRY_STATUS:
            last_error = server_error_text(text)
            break
        last_error = server_error_text(text)
        if attempt == MAX_CHUNK_ATTEMPTS:
            break
        time.sleep(1)
    raise UploadError("Chunk %d 在 %d 次尝试后仍失败（最后状态 %s）：%s。"
                      "已传 Chunk 保留在服务端，Task 未完成，不声称部分成功。"
                      % (chunk_index, MAX_CHUNK_ATTEMPTS, last_status, last_error))


def complete_task(cfg, task_id):
    url = cfg["base_url"] + "/api/tasks/" + task_id + "/complete"
    headers = {"Authorization": cfg["auth"]}
    status, text = http_request("POST", url, headers, None,
                                JSON_TIMEOUT_SECONDS)
    if status not in (200, 201):
        raise UploadError("完成 Task 失败（HTTP %d）：%s。"
                          "Chunk 已保留在服务端，可续传。"
                          % (status, server_error_text(text)))
    data = parse_json(text)
    files = data.get("files") if isinstance(data, dict) else None
    task = data.get("task") if isinstance(data, dict) else None
    return files, task


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="xFile a-Shell uploader：iPhone 大文件分片上传（走 Cloudflare）。")
    parser.add_argument("files", nargs="*", help="要上传的文件（按顺序传）")
    parser.add_argument("--bind-shared", default=None, metavar="NAME",
                        help="确认把本机 device_id 绑定到已有设备文件夹 NAME（合并），不上传文件")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH,
                        help="配置文件路径（默认 ~/.xfile-ashell.json）")
    parser.add_argument("--base-url", default=None, help="服务器地址")
    parser.add_argument("--auth", default=None,
                        help="认证头，形如 'Basic <base64>'；与 "
                             "--username/--password 二选一，--auth 优先")
    parser.add_argument("--username", default=None,
                        help="Basic 认证用户名（与 --password 一起用，"
                             "不用自己算 base64）")
    parser.add_argument("--password", default=None,
                        help="Basic 认证密码（与 --username 一起用）")
    parser.add_argument("--device-id", default=None,
                        help="iOS 设备 UUID（不传时按标准生成一个 v4 UUID，"
                             "存在 ~/Documents/xfile-device-id 里，以后沿用；"
                             "想进原来那个文件夹，须传原来的 UUID）")
    parser.add_argument("--device-name", default=None,
                        help="设备显示名（应由快捷指令取自“获取设备详情 → "
                             "设备名称”后传入；不传则沿用服务器登记的名字）")
    parser.add_argument("--task-id", default=None,
                        help="续传一个已建好的 Task（只传没收到的片）")
    parser.add_argument("--task-max-bytes", type=int, default=TASK_MAX_BYTES,
                        help="Task 总量上限（默认 2 GiB；仅供测试调小）")
    parser.add_argument("--cleanup", action="store_true",
                        help="上传成功后删除本地输入文件（慎用）")
    args = parser.parse_args(argv)

    lines = LiveLines()
    failed = False
    failure_message = ""
    uploaded_files = []
    # 结果文件用的计数（先初始化，避免异常发生在收集之前时未定义）
    received_count = len(args.files)
    total = 0
    skipped = []
    dropped = []
    try:
        # 配置文件：--config 优先；没有就试 ~/Documents/xfile-ashell.json
        #（a-Shell 里 Documents 是看得见、摸得着的地方）。
        config_path = args.config
        if not os.path.isfile(config_path):
            alt = os.path.join(os.path.expanduser("~/Documents"),
                               "xfile-ashell.json")
            if os.path.isfile(alt):
                config_path = alt
        cfg = load_config(config_path, args)
        if cfg.get("_device_id_generated"):
            lines.append("首次运行：已按标准生成设备 UUID %s，保存在 %s（新设备）"
                         % (cfg["device_id"], cfg.get("_device_id_file", "")))

        if args.bind_shared:
            # 快捷指令确认弹窗后调用：绑定到已有设备文件夹并合并。
            status, text = http_request(
                "POST", cfg["base_url"] + "/api/devices/bind",
                {"Content-Type": "application/json",
                 "Authorization": cfg["auth"]},
                json.dumps({"device_id": cfg["device_id"],
                            "target_name": args.bind_shared,
                            "confirm": True}).encode("utf-8"),
                JSON_TIMEOUT_SECONDS)
            if status != 200:
                raise UploadError("绑定失败（HTTP %d）：%s"
                                  % (status, server_error_text(text)))
            lines.append("已绑定到「%s」文件夹，之后上传与该设备共用目录。"
                         % args.bind_shared)
            lines.append("结果：绑定完成")
            write_result_file(["绑定完成", "共用文件夹：%s" % args.bind_shared])
            return 0
        if not args.files:
            raise UploadError("没有要上传的文件。")

        # 1. 收文件（只取元数据，不读内容）
        files, skipped = collect_files(args.files)
        if not files:
            raise UploadError("没有可上传的文件（%d 个输入全部失败）。"
                              % len(args.files))

        # 2. 总量超限：从末尾整文件移除（不截断）
        kept, dropped, total = apply_task_cap(files, args.task_max_bytes)
        if not kept:
            raise UploadError("所选文件总量超过上限，全部文件均已按规则移除，"
                              "未发送任何文件。")
        files = kept
        total = assign_offsets(files)
        lines.append("收到文件数：%d" % len(args.files))
        lines.append("可上传文件数：%d；跳过：%d；总量：%d 字节"
                     % (len(files), len(skipped), total))
        for i, f in enumerate(files):
            lines.append("#%d %s — %d 字节" % (i + 1, f["name"], f["size"]))
        for s in skipped:
            lines.append("跳过 #%d：%s" % (s["index"], s["reason"]))
        for name in dropped:
            lines.append("未发送（超上限，从末尾移除）：%s" % name)

        # 3. 建 Task 或续传
        if args.task_id:
            task = get_task(cfg, args.task_id)
            # 校验 Task 里的文件与本地一致（名、大小、顺序）
            tfiles = task.get("files") or []
            if len(tfiles) != len(files):
                raise UploadError("续传的 Task 文件数（%d）与本地（%d）不一致，"
                                  "不能续传。" % (len(tfiles), len(files)))
            for tf, lf in zip(tfiles, files):
                if tf.get("name") != lf["name"] or tf.get("size") != lf["size"]:
                    raise UploadError("续传的 Task 文件与本地不一致（%s），不能续传。"
                                      % lf["name"])
            if task.get("chunk_size_bytes", CHUNK_SIZE_BYTES) != CHUNK_SIZE_BYTES:
                raise UploadError("Task 的切片大小与本脚本不一致，不能续传。")
            task_id = task["id"]
            chunks = task.get("chunks") or []
            lines.append("续传 Task：%s；共 %d 片，每片 50 MiB，总量 %d 字节"
                         % (task_id, len(chunks), total))
        else:
            task = create_task(cfg, files, total)
            task_id = task["id"]
            chunks = task.get("chunks") or []
            lines.append("Task 已创建：%s；共 %d 片，每片 50 MiB，总量 %d 字节"
                         % (task_id, len(chunks), total))
        device = task.get("device") or {}
        if device.get("merge_candidate"):
            lines.append("提示：已有设备使用名称「%s」，本次先传到「%s」。"
                         "确认是同一台手机后，在快捷指令里加确认弹窗，"
                         "再运行本脚本 --bind-shared %s 合并到同一文件夹。"
                         % (device["merge_candidate"].get("name"),
                            device.get("dir_name"),
                            device["merge_candidate"].get("name")))
        if device.get("date") and device.get("dir_name"):
            lines.append("上传位置：%s / %s" % (device["date"], device["dir_name"]))

        # 4. 逐片上传（每次只在内存里放一片）
        chunk_count = len(chunks)
        for ci in range(chunk_count):
            chunk_info = chunks[ci]
            if chunk_info.get("received"):
                lines.append("Chunk %d/%d 已在服务端（跳过）"
                             % (ci + 1, chunk_count))
                continue
            chunk_start = ci * CHUNK_SIZE_BYTES
            chunk_end = min(total, chunk_start + CHUNK_SIZE_BYTES)
            if chunk_end - chunk_start > HTTP_MAX_REQUEST_BYTES:
                raise UploadError("Chunk %d 超过单请求 100,000,000 字节上限，"
                                  "已停止。" % ci)
            chunk_bytes, chunk_sha = read_chunk(files, chunk_start, chunk_end)
            lines.append("正在上传 Chunk %d/%d（%d 字节）…"
                         % (ci + 1, chunk_count, chunk_end - chunk_start))
            try:
                upload_chunk(cfg, task_id, ci, chunk_bytes, chunk_sha)
            finally:
                chunk_bytes = None  # 释放本片，再读下一片
            pct = (ci + 1) * 100 // chunk_count if chunk_count else 100
            lines.append("Chunk %d/%d 已上传（%d%%）"
                         % (ci + 1, chunk_count, pct))

        # 5. 完成 Task（服务端校验并原子发布）
        result_files, result_task = complete_task(cfg, task_id)
        lines.append("完成：服务器已校验并发布全部文件。")
        final_names = []
        if isinstance(result_task, dict) and isinstance(result_task.get("files"), list):
            final_names = [f.get("name") for f in result_task["files"]]
        for i, f in enumerate(files):
            shown = final_names[i] if i < len(final_names) and final_names[i] else f["name"]
            lines.append("#%d %s — %d 字节 — 已发送" % (i + 1, shown, f["size"]))
            uploaded_files.append(f["path"])
        if isinstance(result_task, dict) and isinstance(result_task.get("device"), dict):
            dev = result_task["device"]
            if dev.get("first_completed"):
                lines.append("提示：这是该设备的首次完成上传（改名弹窗只出现一次）。")
        lines.append("结果：上传完成")
    except UploadError as exc:
        failed = True
        failure_message = str(exc)
        lines.append("失败：" + failure_message)
        lines.append("结果：上传未完成")
    except Exception as exc:
        failed = True
        failure_message = str(exc) or exc.__class__.__name__
        lines.append("失败：" + failure_message)
        lines.append("结果：上传未完成")

    # 结果文件只写精简版（终端实时输出不动）：收到几个、多大、成功几个、
    # 失败几个；失败才列出是哪些和简单原因。
    result_lines = []
    success_count = 0 if failed else len(uploaded_files)
    failed_count = received_count - success_count
    if failed:
        result_lines.append("上传未完成")
    elif failed_count > 0:
        result_lines.append("上传部分成功")
    else:
        result_lines.append("上传完成")
    result_lines.append("收到：%d 个文件，共 %s"
                        % (received_count, fmt_size(total)))
    result_lines.append("成功：%d 个" % success_count)
    result_lines.append("失败：%d 个" % failed_count)
    if failed:
        # 整批失败：只给一个共享原因
        result_lines.append("原因：" + (failure_message or "未知原因"))
    else:
        # 成功但个别文件没进来（跳过 / 超上限）：逐个列出
        failed_items = []
        for s in skipped:
            name = os.path.basename(s.get("path", "")) or "?"
            failed_items.append((name, s.get("reason", "")))
        for name in dropped:
            failed_items.append((name, "总量超上限，从末尾移除"))
        if failed_items:
            result_lines.append("失败：")
            for name, reason in failed_items:
                result_lines.append("- %s（原因：%s）" % (name, reason))
    write_result_file(result_lines)

    if not failed and args.cleanup:
        for path in uploaded_files:
            try:
                os.remove(path)
                log("已删除本地文件：%s" % os.path.basename(path))
            except Exception as exc:
                log("删除本地文件失败：%s（%s）" % (os.path.basename(path), exc))

    if failed:
        # 续传信息：Task id 在行里已打印；这里再给一句，方便下次 --task-id
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
