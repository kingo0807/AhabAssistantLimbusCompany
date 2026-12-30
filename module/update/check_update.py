from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable
from urllib.parse import urlparse

import requests
from markdown_it import MarkdownIt
from packaging.version import parse

from module.config import cfg
from module.logger import log

md_renderer = MarkdownIt("gfm-like", {"html": True})

# 自建更新源。程序启动时会把工作目录切到程序所在目录，因此这里读的是安装根目录下的
# update_url.txt；换服务器只要改这个文件，不用重新打包。
DEFAULT_UPDATE_MANIFEST = "https://dl.wangyuyue.xyz/aalc/latest.json"


def update_manifest_url() -> str:
    """返回自建更新源的清单地址，优先使用安装目录下 update_url.txt 的覆盖值。"""
    path = os.path.join(os.getcwd(), "update_url.txt")
    try:
        with open(path, "r", encoding="utf-8") as f:
            url = f.read().strip()
        if url:
            return url
    except OSError:
        pass
    return DEFAULT_UPDATE_MANIFEST


DEFAULT_REPO_OWNER = "KIYI671"
DEFAULT_REPO_NAME = "AhabAssistantLimbusCompany"

_CDK_ERROR_MESSAGES = {
    7001: "Mirror酱 CDK 已过期",
    7002: "Mirror酱 CDK 错误",
    7003: "Mirror酱 CDK 今日下载次数已达上限",
    7004: "Mirror酱 CDK 类型和待下载的资源不匹配",
    7005: "Mirror酱 CDK 已被封禁",
}


class UpdateStatus(Enum):
    """
    定义更新状态的枚举类

    该枚举类用于表示更新操作的三种可能结果状态：
    - SUCCESS 表示更新操作成功
    - UPDATE_AVAILABLE 表示有可用的更新
    - FAILURE 表示更新操作失败
    """

    SUCCESS = 1
    UPDATE_AVAILABLE = 2
    FAILURE = 0


@dataclass(slots=True)
class UpdateCheckResult:
    """无头更新检查的结果数据。"""

    status: UpdateStatus
    new_version: str = ""
    is_current_version_latest: bool = False
    is_prerelease: bool = False
    release_note_html: str = ""
    github_assets_url: str | None = None
    error_msg: str = ""
    skipped: bool = False


@dataclass(slots=True)
class DownloadUrlResult:
    """下载地址解析结果。"""

    url: str | None = None
    error_msg: str = ""
    error_code: int | None = None
    failed: bool = False
    # 命中增量包时记下全量包地址，下载失败可以回退到它。
    fallback_url: str | None = None


def remove_images_from_markdown(markdown_content: str) -> str:
    """从 Markdown 内容中移除图片。"""
    img_pattern = re.compile(r"!\[.*?\]\(.*?\)")
    return img_pattern.sub("", markdown_content)


def build_release_note_content(raw_content: str) -> str:
    """统一整理更新日志正文，供不同更新源复用。"""
    content = remove_images_from_markdown(raw_content)
    content = re.sub(
        r"\r\n\r\n\[.*?Mirror酱.*?CDK.*?下载\]\(https?://.*?mirrorchyan\.com[^\)]*\)",
        "",
        content,
        flags=re.IGNORECASE,
    )
    return content


def render_release_note_html(raw_content: str) -> str:
    """将整理后的更新日志渲染为弹窗可展示的 HTML。"""
    content = build_release_note_content(raw_content)
    return "<style>a {color: #586f50; font-weight: bold;}</style>" + md_renderer.render(content)


def get_download_url_from_assets(assets: list[dict[str, Any]]) -> str | None:
    """从资产列表中获取 .7z 文件的下载 URL。"""
    for asset in assets:
        if asset["name"].endswith(".7z"):
            return asset["browser_download_url"]
    return None


def _fetch_manifest() -> dict[str, Any]:
    """读取自建更新源清单 latest.json。"""
    response = requests.get(update_manifest_url(), timeout=10, headers=cfg.useragent)
    response.raise_for_status()
    return response.json()


def check_update_info_custom() -> dict[str, Any]:
    """从自建更新源读取版本信息，沿用原更新源的数据结构。"""
    data = _fetch_manifest()
    return {"version_name": data["version"], "release_note": data.get("notes", "")}


def _pick_download_url(data: dict[str, Any]) -> tuple[str, str | None]:
    """从清单里选出这次要下载的包地址，返回 (下载地址, 全量包兜底地址)。

    规则：清单若带 incremental 块，且 base_version 与当前版本完全相等，
    才用增量包；否则一律回落到全量包 url。基线不匹配时套用增量包会把
    安装目录改坏，所以这里必须严格相等，不能“小于等于”或“更高版本”。
    没命中增量包时兜底地址为 None。
    """
    full_url = str(data.get("url") or "")

    # 多基线：incremental_list 里每条补丁都带自己的 base_version，按当前版本挑一条。
    # 命中不了再走下面的单基线 incremental 和老逻辑。
    entries = data.get("incremental_list")
    if isinstance(entries, list) and entries:
        try:
            current = parse(cfg.version.lstrip("Vv"))
        except Exception:
            current = None
        if current is not None:
            for item in entries:
                if not isinstance(item, dict):
                    continue
                base_version = str(item.get("base_version") or "").strip()
                patch_url = str(item.get("url") or "").strip()
                if not base_version or not patch_url or not is_valid_url(patch_url):
                    continue
                try:
                    matched = parse(base_version.lstrip("Vv")) == current
                except Exception:
                    matched = False
                if matched:
                    log.info(f"命中增量更新：{base_version} -> {data.get('version')}")
                    return patch_url, full_url
            bases = "、".join(
                str(item.get("base_version") or "")
                for item in entries
                if isinstance(item, dict) and item.get("base_version")
            )
            log.info(f"增量包基线为 {bases}，当前版本 {cfg.version}，改用全量包")
            return full_url, None

    incremental = data.get("incremental")
    if not isinstance(incremental, dict):
        return full_url, None

    base_version = str(incremental.get("base_version") or "").strip()
    patch_url = str(incremental.get("url") or "").strip()
    if not base_version or not patch_url or not is_valid_url(patch_url):
        return full_url, None

    try:
        if parse(cfg.version.lstrip("Vv")) != parse(base_version.lstrip("Vv")):
            log.info(f"增量包基线为 {base_version}，当前版本 {cfg.version}，改用全量包")
            return full_url, None
    except Exception:
        log.info("增量包基线与当前版本无法比较，改用全量包")
        return full_url, None

    log.info(f"命中增量更新：{base_version} -> {data.get('version')}")
    return patch_url, full_url


def check_update_info_github() -> dict[str, Any]:
    """把自建更新源的结果包装成 GitHub release 的形状，让下载与版本比较逻辑原样复用。

    返回: {"tag_name": ..., "body": ..., "assets": [...], "fallback_url": ...}
    """
    data = _fetch_manifest()
    download_url, fallback_url = _pick_download_url(data)
    return {
        "tag_name": data["version"],
        "body": data.get("notes", ""),
        "assets": [{"name": "AALC.7z", "browser_download_url": download_url}],
        "fallback_url": fallback_url,
    }


def check_update_info_mirrorchyan(
    cdk: str = "",
    *,
    user: str = DEFAULT_REPO_OWNER,
    repo: str = DEFAULT_REPO_NAME,
) -> Any:
    """从 mirror酱 获取最新发布版本的信息。"""
    del user
    if not cfg.update_prerelease_enable:
        response = requests.get(
            f"https://mirrorchyan.com/api/resources/AALC/latest?current_version={cfg.version}&user_agent={repo}&cdk={cdk}",
            timeout=10,
            headers=cfg.useragent,
        )
    else:
        response = requests.get(
            f"https://mirrorchyan.com/api/resources/AALC/latest?current_version={cfg.version}&user_agent={repo}&channel=beta&cdk={cdk}",
            timeout=10,
            headers=cfg.useragent,
        )
    if cdk == "":
        return response.json()["data"]
    return response


def _compute_version_gate_state(version: str):
    current_version = parse(cfg.version.lstrip("Vv"))
    latest_version = parse(version.lstrip("Vv"))
    return (
        current_version,
        latest_version,
        current_version == latest_version,
        current_version.is_prerelease,
    )


def _evaluate_release(
    *,
    version: str,
    raw_release_note: str,
    github_assets_url: str | None,
    require_assets_url: bool,
) -> UpdateCheckResult:
    current_version, latest_version, is_latest, is_prerelease = _compute_version_gate_state(version)
    if require_assets_url and github_assets_url is None:
        return UpdateCheckResult(
            status=UpdateStatus.SUCCESS,
            new_version=version,
            is_current_version_latest=is_latest,
            is_prerelease=is_prerelease,
            github_assets_url=None,
        )
    if latest_version > current_version:
        return UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            new_version=version,
            is_current_version_latest=is_latest,
            is_prerelease=is_prerelease,
            release_note_html=render_release_note_html(raw_release_note),
            github_assets_url=github_assets_url,
        )
    return UpdateCheckResult(
        status=UpdateStatus.SUCCESS,
        new_version=version,
        is_current_version_latest=is_latest,
        is_prerelease=is_prerelease,
        github_assets_url=github_assets_url,
    )


def check_latest_update(
    *,
    flag: bool = False,
    user: str = DEFAULT_REPO_OWNER,
    repo: str = DEFAULT_REPO_NAME,
) -> UpdateCheckResult:
    """执行无头版本更新检查：从自建更新源读清单，失败时回退同一来源再试一次。"""
    del user, repo
    if flag and not cfg.get_value("check_update"):
        return UpdateCheckResult(status=UpdateStatus.SUCCESS, skipped=True)

    try:
        data = check_update_info_custom()
        version = data["version_name"]
        return _evaluate_release(
            version=version,
            raw_release_note=data["release_note"],
            github_assets_url=None,
            require_assets_url=False,
        )
    except Exception as e:
        # 自建源失败后仍按原有回退流程再试一次，避免偶发网络抖动直接报失败。
        log.error(f"从自建更新源检查更新失败:{e},尝试回退")
        try:
            data = check_update_info_github()
            version = data["tag_name"]
            github_assets_url = get_download_url_from_assets(data["assets"])
            return _evaluate_release(
                version=version,
                raw_release_note=data["body"],
                github_assets_url=github_assets_url,
                require_assets_url=True,
            )
        except Exception as e:
            log.error(f"自建更新源检查失败:{e}")
            return UpdateCheckResult(status=UpdateStatus.FAILURE)


def resolve_assets_download_url(
    github_assets_url: str | None = None,
    *,
    user: str = DEFAULT_REPO_OWNER,
    repo: str = DEFAULT_REPO_NAME,
) -> DownloadUrlResult:
    """返回自建更新源里 .7z 的下载地址（命中增量包时带上全量包兜底地址）。"""
    del github_assets_url, user, repo
    try:
        data = _fetch_manifest()
        download_url, fallback_url = _pick_download_url(data)
        return DownloadUrlResult(url=download_url or None, fallback_url=fallback_url)
    except Exception as e:
        log.error(f"更新失败:{e}")
        return DownloadUrlResult(failed=True)


def is_valid_url(url: str) -> bool:
    """判断给定的URL是否包含有效的 scheme 与 netloc。"""
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except Exception:
        return False


def _resolve_download_filename(assets_url: str) -> str:
    file_name = assets_url.split("/")[-1]
    if "7z" not in file_name:
        return "AALC.zip"
    if "AALC" in file_name:
        return "AALC.7z"
    return file_name


def _download_file(
    assets_url: str,
    file_name: str,
    on_progress: Callable[[int], None] | None,
) -> None:
    started = time.time()
    last_percent = -1
    with requests.get(assets_url, stream=True, timeout=10) as response:
        response.raise_for_status()
        total_size = int(response.headers.get("content-length", 0))
        downloaded = 0
        os.makedirs("update_temp", exist_ok=True)
        file_path = os.path.join("update_temp", file_name)
        log.info(f"开始下载 {file_name}（{total_size / 1048576:.1f} MB）来自 {assets_url}")

        # 256 KB 一块且只在百分比变化时发信号：之前是 1 KB 一块、每块都发一次
        # Qt 进度信号，一个 153 MB 的包要发 15 万次，明显拖慢下载。
        with open(file_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=262144):
                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)
                if total_size > 0:
                    percent = int(downloaded / total_size * 100)
                    if percent != last_percent:
                        last_percent = percent
                        if on_progress is not None:
                            on_progress(percent)
                        if percent and percent % 10 == 0:
                            elapsed = max(time.time() - started, 0.001)
                            log.info(
                                f"下载进度 {percent}%（{downloaded / 1048576:.1f}/"
                                f"{total_size / 1048576:.1f} MB，{downloaded / elapsed / 1048576:.2f} MB/s）"
                            )
        elapsed = max(time.time() - started, 0.001)
        if downloaded:
            log.info(
                f"下载完成：{downloaded / 1048576:.1f} MB，用时 {elapsed:.1f}s，"
                f"平均 {downloaded / elapsed / 1048576:.2f} MB/s"
            )


def _extract_ocr_archive(file_name: str) -> bool:
    exe_path = os.path.abspath("./assets/binary/7za.exe")
    download_file_path = os.path.join("./update_temp", file_name)
    destination = os.path.abspath("./3rdparty")
    try:
        if os.path.exists(exe_path):
            subprocess.run(
                [exe_path, "x", download_file_path, f"-o{destination}", "-aoa"],
                check=True,
            )
        else:
            shutil.unpack_archive(download_file_path, destination)
        log.info("OCR解压完成，请重启AALC")
        return True
    except Exception:
        input("解压失败，按回车键重新解压. . .多次失败请手动下载更新")
        return False


def update(
    assets_url: str,
    *,
    on_progress: Callable[[int], None] | None = None,
    on_download_complete: Callable[[str], None] | None = None,
    on_download_finished: Callable[[], None] | None = None,
    fallback_url: str | None = None,
) -> bool | None:
    """从给定的 URL 下载更新文件到本地；增量包下载失败时用 fallback_url 重试。"""
    if not is_valid_url(assets_url):
        log.error("更新失败：获取的URL无效 ")
        return None

    file_name = _resolve_download_filename(assets_url)
    log.info(f"正在下载 {file_name} ...")

    try:
        _download_file(assets_url, file_name, on_progress)
        log.info("下载进度100%")
        if "OCR" in file_name:
            return _extract_ocr_archive(file_name)
        if on_download_complete is not None:
            on_download_complete(file_name)
    except requests.exceptions.RequestException as e:
        # 增量包可能已被清理或发布不完整，回退到全量包再试一次。
        if fallback_url:
            log.warning(f"增量包下载失败，改用全量包重试: {e}")
            return update(
                fallback_url,
                on_progress=on_progress,
                on_download_complete=on_download_complete,
                on_download_finished=on_download_finished,
            )
        log.error(f"下载失败，请检查网络: {e}")
    except OSError as e:
        log.error(f"文件操作失败: {e}")
    finally:
        # 无论下载成功、失败还是中途结束，都通知调用方收尾（如隐藏进度环）。
        if on_download_finished is not None:
            on_download_finished()
    return None


def start_update(assert_name: str) -> None:
    source_file = os.path.abspath("./AALC Updater.exe")
    subprocess.Popen([source_file, assert_name], creationflags=subprocess.DETACHED_PROCESS)
