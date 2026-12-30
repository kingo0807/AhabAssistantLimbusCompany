from time import monotonic, sleep

from module.automation import TextMatchResult, auto
from module.config import cfg, theme_list
from module.decorator.decorator import begin_and_finish_time_log
from module.logger import log
from module.update.shop_capture import capture_stall
from tasks.base.back_init_menu import back_init_menu
from utils.path_manager import path_manager


def _drag_select_pack(pack, *, timeout: float = 6.0, interval: float = 0.5) -> bool:
    # 拖拽一次，之后只看「卡包列表是不是真的切走了」：连续三次截图都读不到卡包缩略图就返回 True。
    # 2026-12-30 R-005：上游 57e10e2b 的判据还要求同时看到后续页面标志（legend_assets / event_effect_button /
    # select_encounter_reward_card_assets）。12-20、12-25 的日志里，第 1 层选完包后进的过渡页这三个标志
    # 一个都匹配不上（legend 最高 0.40），于是被误判成「未能确认卡包选择成功」→ 回主界面 → 90 秒超时 →
    # 重启游戏。重启后直接就从第 1 层寻路继续、到第 2 层才再选包，说明拖拽其实早就成功了（选中的卡包已生效）。
    # 所以这里退回 e0d84d93 的判据：卡包列表稳定消失就算成功，不再要求看到后续页面标志。
    auto.mouse_drag_down(pack[0], pack[1])
    deadline = monotonic() + timeout
    left_frames = 0
    while monotonic() < deadline:
        screenshot = auto.take_screenshot(interval=interval)
        if monotonic() >= deadline:
            break
        if screenshot is None:
            left_frames = 0
        else:
            packs = auto.find_element(
                "mirror/theme_pack/theme_pack_features.png", find_type="image_with_multiple_targets"
            )
            left_frames = left_frames + 1 if not packs else 0
            if left_frames >= 3:
                return True
        sleep(min(interval, max(0, deadline - monotonic())))
    # 没确认拖拽生效时留一张现场图，方便定位下一次的卡住界面（capture_stall 自己吞异常）。
    capture_stall("theme_pack")
    log.info("未能确认卡包选择成功，重试")
    return False


def get_theme_pack_difficulty():
    if auto.find_element("mirror/theme_pack/normal_assets.png", take_screenshot=True):
        return "normal"
    if auto.find_element("mirror/theme_pack/hard_assets.png"):
        return "hard"


def switch_theme_pack_difficulty(hard_mode=False):
    target = "hard" if hard_mode else "normal"
    current = get_theme_pack_difficulty()
    if current is None:
        log.info("无法确认当前镜牢主题包难度，继续选择主题包")
        return
    if current == target:
        return
    if not auto.click_element(f"mirror/theme_pack/{current}_assets.png"):
        log.info("无法确认当前镜牢主题包难度，继续选择主题包")
        return
    sleep(2)  # 等待难度切换动画结束及主题包重新加载
    switched = get_theme_pack_difficulty()
    log.info(f"镜牢主题包难度切换{'成功' if switched == target else '失败'}: {current} -> {switched}")


@begin_and_finish_time_log(task_name="选择镜牢主题包")
# 选择镜牢主题包
def select_theme_pack(hard_mode=False, floor=None, team_num=None, use_custom_theme_pack_weight=False):
    loop_count = 30
    auto.model = "clam"
    scale = cfg.set_win_size / 1080
    if path_manager.current_language == "zh_cn":
        theme_pack_list_zh = theme_list.get_effective_theme_pack_list(
            hard_mode, "zh_cn", team_num, use_custom_theme_pack_weight
        )
        theme_pack_list_en = {}
    elif path_manager.current_language == "en":
        theme_pack_list_zh = {}
        theme_pack_list_en = theme_list.get_effective_theme_pack_list(
            hard_mode, "en", team_num, use_custom_theme_pack_weight
        )
    else:
        theme_pack_list_zh = theme_list.get_effective_theme_pack_list(
            hard_mode, "zh_cn", team_num, use_custom_theme_pack_weight
        )
        theme_pack_list_en = theme_list.get_effective_theme_pack_list(
            hard_mode, "en", team_num, use_custom_theme_pack_weight
        )
    # 游戏更新后新增的主题包尚未收录时的兜底权重，取自「未知 / unknown」配置项
    unknown_weight = int(theme_pack_list_zh.get("未知", theme_pack_list_en.get("unknown", -5)))
    refresh_times = 3
    if auto.find_element("mirror/road_in_mir/legend_assets.png", take_screenshot=True):
        return None
    while True:
        # 自动截图
        if auto.take_screenshot() is None:
            continue

        try:
            if floor == 5 and cfg.select_event_pack:
                if all_theme_pack := auto.find_element(
                    "mirror/theme_pack/theme_pack_features.png",
                    find_type="image_with_multiple_targets",
                ):
                    all_theme_pack.sort(key=lambda pos: (pos[0], pos[1]))
                    log.debug(f"选择卡包: {all_theme_pack[0]}")
                    if not _drag_select_pack(all_theme_pack[0]):
                        break
                    msg = "此次主题包选择了最左边的（活动）卡包"
                    log.info(msg)
                    return "（活动包）"
            weight_list = []
            pack_name = []
            if all_theme_pack := auto.find_element(
                "mirror/theme_pack/theme_pack_features.png",
                find_type="image_with_multiple_targets",
                take_screenshot=True,
            ):
                if floor == 5 and cfg.skip_event_pack:
                    all_theme_pack.sort(key=lambda pos: (pos[0], pos[1]))
                    all_theme_pack.pop(0)  # 删除最左边的卡包
                for pack in all_theme_pack:
                    top_left = (
                        max(pack[0] - 210 * scale, 0),
                        max(pack[1] - 60 * scale, 0),
                    )
                    bottom_right = (
                        min(pack[0] + 60 * scale, cfg.set_win_size * 16 / 9),
                        min(pack[1] + 390 * scale, cfg.set_win_size),
                    )
                    crop = (top_left[0], top_left[1], bottom_right[0], bottom_right[1])
                    result = auto.find_language_text(theme_pack_list_zh, theme_pack_list_en, crop)
                    if isinstance(result, TextMatchResult):
                        theme_pack_weight = result.value
                        theme_pack_name = result.text
                    else:
                        theme_pack_weight = unknown_weight
                        # R-004：把 OCR 原文带上。否则事后只看到一个 unknown，
                        # 没法判断是「这个包本来不在表里」还是「OCR 读歪了」。
                        # 原文里的逗号换成顿号，避免破坏 M6 「候选=A,B,C」的逗号分隔。
                        raw = ""
                        try:
                            texts = auto.get_text_from_screenshot(crop) or []
                            raw = "".join(t.strip() for t in texts).replace(" ", "").replace(",", "、")
                        except Exception:
                            raw = ""
                        theme_pack_name = f"unknown(原文={raw})" if raw else "unknown"

                    weight_list.append(theme_pack_weight)  # 采用最大值的形式，权重越大，优先级越高
                    pack_name.append(theme_pack_name)

                # 选择权重最大的主题包
                max_weight = max(weight_list)
                log.debug(f"当前主题包权重列表：{list(zip(pack_name, weight_list))}")
                # 如果存在权重最大值大于等于优选阈值的主题包，则选择该主题包
                if max_weight >= int(theme_list.preferred_thresholds):
                    max_index = weight_list.index(max_weight)
                    pack = all_theme_pack[max_index]
                    log.debug(f"选择卡包: {pack}")
                    if not _drag_select_pack(pack):
                        break
                    msg = f"此次选择卡包关键词：{pack_name[max_index]}"
                    log.info(msg)
                    # 同屏候选一起记下来（只记名字，不记权重）：调权重要知道「没被选中的本来是哪些」
                    _floor_tag = f"第{floor}层" if floor else "楼层未知"
                    log.info(f"[镜牢] {_floor_tag} 选包 候选={','.join(pack_name)} 选中={pack_name[max_index]}")
                    return pack_name[max_index]

        except Exception as e:
            log.error(f"识别主题包出错:{e}")
            continue

        if refresh_times >= 0 and auto.click_element("mirror/theme_pack/refresh_assets.png"):
            refresh_times -= 1
            auto.mouse_to_blank()
            sleep(1)
            continue
        if refresh_times >= 0 and loop_count < 15:
            auto.mouse_to_blank(move_back=False)

        # 如果多次刷新仍无达到优选阈值的主题包，则选择权重最大的主题包
        if refresh_times <= 0:
            try:
                max_weight = max(weight_list)
                max_index = weight_list.index(max_weight)
                pack = all_theme_pack[max_index]
                log.debug(f"选择卡包: {pack}")
                if not _drag_select_pack(pack):
                    break
                log.debug("无匹配最低阈值的主题包，选择最高权重主题包")
                msg = f"无匹配最低阈值的主题包，选择最高权重主题包\n此次选择卡包关键词：{pack_name[max_index]}"
                log.info(msg)
                _floor_tag = f"第{floor}层" if floor else "楼层未知"
                log.info(f"[镜牢] {_floor_tag} 选包 候选={','.join(pack_name)} 选中={pack_name[max_index]}")
                return pack_name[max_index]
            except Exception as e:
                log.error(f"选择主题包出错:{e},尝试回到初始界面")
                back_init_menu()
                break

        loop_count -= 1
        if loop_count < 20:
            auto.model = "normal"
        if loop_count < 10:
            auto.model = "aggressive"
        if loop_count < 0:
            log.error("无法选取主题包,尝试回到初始界面")
            back_init_menu()
            break
    log.error("无法选取主题包,尝试回到初始界面")
    back_init_menu()
