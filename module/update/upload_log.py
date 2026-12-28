"""把本地运行日志、镜牢战绩和截图打包上传到自建服务，方便远程排查问题。

服务端约定：
  POST <清单主机>/upload
  Header X-AALC-Token: 安装目录 upload.txt 里的口令
  Header X-AALC-Name:  上报文件名
  Body: 原始 zip 字节
"""

import base64
import io
import os
import re
import zipfile
from datetime import datetime

import requests

from module.logger import log
from module.update.check_update import update_manifest_url

# 2026-11-14：一局镜牢的日志 + 商店截图 + 队伍截图 + 战绩 CSV 一起传，8MB 不够。
# 仍然直连局域网 NanoKVM Go（不走 Cloudflare 隧道），上限放宽到 12MB。
# 2026-12-28：12-25 一天就写满 50MB 本地日志，故放大到 64MB（设备 /srv 还有 12G 空）；
# 设备端 aalc-serve.py 的 MAX_BYTES 同为 64MB，两边必须对齐。
MAX_BYTES = 64 * 1024 * 1024
# 日志部分：当前文件 + 最近几份轮转文件（原始字节）。
# 2026-12-14：原来只带「当前 + 上一份最后 5MB」，等于最多 ~2 小时，半天的局必丢
# （12-12 那包日志只剩 19:56~21:57，白天 9 局全被轮转挤掉）。
# 日志文本压缩率实测约 20 倍（6.7MB → 0.33MB），500MB 原始日志进 zip 约 25MB。
# 2026-12-28：本地轮转备份数 20 → 100（my_log.py），这里同步放宽到 101 份 / 500MB / zip 48MB。
LOG_MAX_BYTES = 500 * 1024 * 1024
LOG_FILES_MAX = 101                   # 当前文件 + 最多 100 份轮转
LOG_ZIP_SOFT_CAP = 48 * 1024 * 1024   # 日志在 zip 里最多占这么多，剩下的留给截图
# 截图张数：队伍先装（张数少，是核对人格的唯一依据），商店后装
TEAM_CAPTURES = 2
SHOP_CAPTURES = 5
# 卡住/异常现场图（stall_*）：战斗超时、选包未确认等，最多带 2 张
STALL_CAPTURES = 2
# 镜牢战绩 CSV：几 KB，无条件带（超长时只带尾部）
RECORD_PATH = os.path.join("records", "mirror_runs.csv")
RECORD_MAX_BYTES = 512 * 1024
# zip 收尾（中央目录等）预留
ZIP_ENVELOPE_BYTES = 8 * 1024


def _safe_host_name(text: str, fallback: str = "pc") -> str:
    """机器名可能含中文，而 HTTP 头只接受 latin-1，这里统一压成 ASCII。"""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", text or "").strip("-._")
    return cleaned[:40] or fallback


def upload_endpoint() -> str:
    """从更新清单地址推导上传地址：保留主机，路径换成 /upload。"""
    manifest = update_manifest_url()
    parts = manifest.split("/")
    if len(parts) >= 3:
        return parts[0] + "//" + parts[2] + "/upload"
    return manifest


def read_token() -> str:
    """读取安装根目录下的 upload.txt（口令不写进仓库）。"""
    try:
        with open("./upload.txt", "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _newest_log_file() -> tuple[str, str] | None:
    """logs 目录里最近修改的那个 .log/.txt（debugLog.log 最新的内容在末尾）。"""
    if not os.path.isdir("./logs"):
        return None
    candidates = []
    for name in os.listdir("./logs"):
        path = os.path.join("./logs", name)
        if os.path.isfile(path) and name.lower().endswith((".log", ".txt")):
            candidates.append((os.path.getmtime(path), path, name))
    if not candidates:
        return None
    _, path, name = max(candidates, key=lambda item: item[0])
    return path, name


def _read_records() -> bytes:
    """读镜牢战绩 CSV；没有或读失败时返回空（不影响日志上传）。"""
    try:
        if not os.path.isfile(RECORD_PATH):
            return b""
        size = os.path.getsize(RECORD_PATH)
        with open(RECORD_PATH, "rb") as f:
            if size > RECORD_MAX_BYTES:
                f.seek(size - RECORD_MAX_BYTES)
                f.readline()  # 跳过被截断的半行
            return f.read()
    except OSError as e:
        log.debug(f"读取镜牢战绩失败（已忽略）: {e}")
        return b""


def _capture_candidates() -> list[tuple[str, str]]:
    """[(路径, zip 内文件名)]：队伍截图在前、然后现场图、商店截图在后，各自最新的优先。"""
    try:
        from module.update.shop_capture import latest_captures
    except Exception as e:
        log.debug(f"读取截图失败（已忽略）: {e}")
        return []
    items = list(latest_captures(limit=TEAM_CAPTURES, prefix="team_"))
    # stall_* 是 2026-11 加的「现场图」，之前没进候选，等于存了也传不上来
    items.extend(latest_captures(limit=STALL_CAPTURES, prefix="stall_"))
    items.extend(latest_captures(limit=SHOP_CAPTURES, prefix="shop_"))
    return items


def _log_files(newest: tuple[str, str]) -> list[tuple[str, str, int]]:
    """当前日志 + 最近几份轮转（.1 .2 …），从新到旧，返回 [(zip 内名字, 路径, 字节数)]。"""
    path, name = newest
    files = [(name, path, os.path.getsize(path))]
    for i in range(1, LOG_FILES_MAX):
        candidate = f"{path}.{i}"
        if not os.path.isfile(candidate):
            continue
        size = os.path.getsize(candidate)
        if size <= 0:
            continue
        files.append((f"{name}.{i}", candidate, size))
    return files


def collect_logs(max_bytes: int = MAX_BYTES, note: str = "") -> bytes:
    """打一个 zip：最近几份日志 + 战绩 CSV + 版本 + 备注 + 截图。

    预算顺序：日志（当前 + 最多 4 份轮转，原始字节 ≤24MB，zip 内 ≤5MB）
    → 战绩 CSV / 版本 / 备注（几 KB）→ 队伍截图 → 商店截图。
    图片按顺序装到装不下为止，跳过了哪些、为什么跳过，都写进包内的 upload_manifest.txt。
    """
    buf = io.BytesIO()
    manifest: list[str] = []

    newest = _newest_log_file()
    log_entries: list[tuple[str, str, int]] = []
    if newest is not None:
        try:
            log_entries = _log_files(newest)
        except OSError as e:
            log.debug(f"枚举日志文件失败（已忽略）: {e}")

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 日志从新到旧装：当前文件 → .1 → .2 …，直到原始字节或 zip 预算用完
        remaining = LOG_MAX_BYTES
        for index, (zip_name, path, size) in enumerate(log_entries):
            if remaining <= 0:
                manifest.append(f"logs/{zip_name}\t{size} bytes\t跳过：日志字节预算已用完")
                continue
            if buf.tell() >= LOG_ZIP_SOFT_CAP:
                manifest.append(f"logs/{zip_name}\t{size} bytes\t跳过：zip 日志预算已满")
                continue
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as e:
                log.debug(f"读取日志 {zip_name} 失败（已忽略）: {e}")
                continue
            truncated = False
            budget = min(remaining, size)
            if len(data) > budget:
                data = data[-budget:]
                truncated = True
            remaining -= len(data)
            zf.writestr("logs/" + zip_name + (".tail" if truncated else ""), data)
            note_txt = "（超预算，只留尾部）" if truncated else ""
            manifest.append(f"logs/{zip_name}\t{len(data)} bytes (原文件 {size} bytes{note_txt})")
            if index == 0:
                first_line = data.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
                manifest.append(f"日志首行\t{first_line[:160]}")

        # 镜牢战绩：队伍 / 卡包 / 每层耗时，几 KB，无条件带
        records = _read_records()
        if records:
            zf.writestr("records/mirror_runs.csv", records)
            manifest.append(f"records/mirror_runs.csv\t{len(records)} bytes")

        if os.path.exists("./assets/config/version.txt"):
            with open("./assets/config/version.txt", "r", encoding="utf-8") as f:
                zf.writestr("version.txt", f.read())

        if note.strip():
            zf.writestr("note.txt", note)
            manifest.append(f"note.txt\t{len(note.encode('utf-8'))} bytes")

        # 剩余预算给截图：用 zip 已写入字节数做账，PNG 基本不可压缩，size 即占用
        used = buf.tell()
        for path, name in _capture_candidates():
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if used + size + ZIP_ENVELOPE_BYTES > max_bytes:
                manifest.append(f"captures/{name}\t{size} bytes\t跳过：超出上传上限")
                log.warning(f"截图 {name} 有 {size} 字节，超出上传预算，跳过")
                continue
            with open(path, "rb") as f:
                zf.writestr("captures/" + name, f.read())
            manifest.append(f"captures/{name}\t{size} bytes")
            used = buf.tell()

        zf.writestr("upload_manifest.txt", "\n".join(manifest) + "\n")
    return buf.getvalue()


def upload_logs(note: str = "", timeout: int = 0) -> tuple[bool, str]:
    """打包并上传日志，返回 (是否成功, 提示文本)。调用方应放在后台线程里跑。

    timeout=0 表示按包大小自动算；局域网内一般几秒，给足余量即可。
    """
    token = read_token()
    if not token:
        return False, "未配置上传口令：请在程序目录放一个 upload.txt"

    try:
        payload = collect_logs(note=note)
    except Exception as e:
        log.error(f"打包日志失败:{e}")
        return False, f"打包日志失败:{e}"

    if not payload:
        return False, "没有可上传的日志"

    if timeout <= 0:
        # 按 6 KB/s 保守估，30 秒起步、最多 600 秒（包放大到 64MB）
        timeout = min(600, max(30, len(payload) // 6144 + 15))
    log.info(f"上传 {len(payload)/1024:.0f} KB，超时按 {timeout} 秒")

    name = datetime.now().strftime("%Y%m%d-%H%M%S")
    name += "-" + _safe_host_name(os.environ.get("COMPUTERNAME", "pc")) + ".zip"

    try:
        response = requests.post(
            upload_endpoint(),
            data=payload,
            timeout=timeout,
            headers={
                "X-AALC-Token": token,
                "X-AALC-Name": name,
                "X-AALC-Note": base64.b64encode(note.encode("utf-8")).decode("ascii"),
                "Content-Type": "application/octet-stream",
            },
        )
        response.raise_for_status()
        log.info("日志已上传:" + upload_endpoint())
        return True, "日志已上传，文件名 " + name
    except Exception as e:
        # 把状态码带出来：413 是超过设备端上限，403 是口令错，504 是隧道超时
        status = getattr(getattr(e, "response", None), "status_code", None)
        prefix = f"HTTP {status} " if status else ""
        hint = "（上传超时，可稍后重试）" if status == 504 else ""
        log.error(f"上传日志失败:{prefix}{e}")
        return False, f"上传失败:{prefix}{e}{hint}"
