import ctypes
import json
import os
import struct
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import cv2
import numpy as np
import pyautogui


@dataclass
class CaptureResult:
    """标准化截图结果（统一映射到逻辑手机屏幕坐标系，默认 720x1280）"""
    image_bgr: np.ndarray
    raw_width: int
    raw_height: int
    canonical_width: int
    canonical_height: int
    backend_name: str
    viewport_rect: Optional[Tuple[int, int, int, int]] = None  # (left, top, width, height) 物理桌面坐标


def _normalize_frame(
    img_bgr: np.ndarray,
    target_width: int = 720,
    target_height: int = 1280,
) -> Tuple[np.ndarray, int, int]:
    """
    将原始手机屏幕图像标准化到逻辑基准分辨率。
    - 竖屏 (h >= w): 标准化为 (target_width, target_height) 即 (720, 1280)
    - 横屏 (w > h): 标准化为 (target_height, target_width) 即 (1280, 720)
    """
    raw_h, raw_w = img_bgr.shape[:2]
    if raw_h >= raw_w:
        canon_w, canon_h = target_width, target_height
    else:
        canon_w, canon_h = target_height, target_width

    if raw_w == canon_w and raw_h == canon_h:
        return img_bgr, canon_w, canon_h

    interp = cv2.INTER_AREA if (raw_w > canon_w or raw_h > canon_h) else cv2.INTER_LINEAR
    resized = cv2.resize(img_bgr, (canon_w, canon_h), interpolation=interp)
    return resized, canon_w, canon_h


def detect_active_viewport(
    img_bgr: np.ndarray,
    target_aspect: float = 720.0 / 1280.0,
    strip_titlebar: bool = True,
) -> Tuple[int, int, int, int]:
    """
    在模拟器窗口或渲染区域截图中自动剔除：
    1. 顶部标题栏 / 外框（如 MuMu 顶栏、tacky-borders 发光外框）
    2. 左右黑边/灰边（Pillarbox，常见于 150% DPI 缩放下触发最小窗口宽度时）
    3. 上下黑边/灰边（Letterbox）

    返回:
        (x, y, w, h) 相对于输入图像的有效手机画面区域
    """
    full_h, full_w = img_bgr.shape[:2]
    if full_w < 60 or full_h < 60:
        return (0, 0, full_w, full_h)

    left, top, right, bottom = 0, 0, full_w, full_h

    # 1. 如果包含窗口外壳（如 tacky-borders 边框 + MuMu 顶栏），先定位标题栏底部和外框
    if strip_titlebar:
        # 剔除最外层 0~10px 的窗口装饰边框（如 tacky-borders 彩色边或细暗边）
        max_outer = min(12, full_w // 20)
        # 检查顶部标题栏：MuMu 标题栏通常在 28~90px（随 100%~200% DPI 变化），
        # 标题栏底部常见若干行纯色暗条 (BGR ~ [32,32,32], std < 2.5)
        search_top_max = min(110, full_h // 6)
        inner_x1 = min(max_outer + 8, full_w // 4)
        inner_x2 = max(full_w - max_outer - 8, full_w * 3 // 4)
        if inner_x2 > inner_x1:
            row_stds = np.std(img_bgr[:search_top_max, inner_x1:inner_x2], axis=(1, 2))
            row_means = np.mean(img_bgr[:search_top_max, inner_x1:inner_x2], axis=(1, 2))
            # 寻找标题栏底部的纯暗色过渡带（至少连续 3 行 std < 3.0 且 mean < 55）
            flat_dark = (row_stds < 3.0) & (row_means < 55.0)
            # 在 y >= 24 处寻找最后一段连续纯暗带之后的第一行
            title_bottom = 0
            run_len = 0
            for y in range(20, search_top_max):
                if flat_dark[y]:
                    run_len += 1
                    if run_len >= 3:
                        title_bottom = y + 1
                else:
                    if title_bottom > 0:
                        break
                    run_len = 0
            if 24 <= title_bottom <= search_top_max:
                top = title_bottom

        # 剔除底部的细外框（如 1~10px tacky-borders 或纯色窗框）
        y_mid_1 = min(top + 20, full_h - 1)
        y_mid_2 = max(full_h - 20, y_mid_1 + 1)
        for b_off in range(1, max_outer + 1):
            row = img_bgr[full_h - b_off, inner_x1:inner_x2]
            row_std = float(np.std(row))
            row_mean = float(np.mean(row))
            # 非常暗的窗框或高亮度彩色外框且与内部显著不同
            if row_std < 3.0 and row_mean < 45.0:
                bottom = full_h - b_off
            elif b_off <= 6 and np.mean(np.abs(row.astype(float) - img_bgr[full_h - b_off - 1, inner_x1:inner_x2].astype(float))) > 35.0:
                bottom = full_h - b_off

        # 剔除左右最外层窗口装饰边（如 5px tacky-borders 霓虹框 + 3px 暗边框）
        def _trim_outer_side(is_left: bool) -> int:
            limit = min(14, full_w // 12)
            trimmed = 0
            y1 = min(top + max(10, (bottom - top) // 8), bottom - 1)
            y2 = max(bottom - max(10, (bottom - top) // 8), y1 + 1)
            for off in range(limit):
                x_idx = off if is_left else (full_w - 1 - off)
                col = img_bgr[y1:y2, x_idx]
                col_std = float(np.std(col))
                col_mean = float(np.mean(col))
                # 检测纯暗边框
                if col_std < 6.0 and col_mean < 45.0:
                    trimmed = off + 1
                # 检测 tacky-borders 外发光边（外侧 1~6px 亮度跳变且内侧紧邻暗窗框）
                elif off < 6:
                    next_x = (off + 1) if is_left else (full_w - 2 - off)
                    # 查看未来 1~4px 内是否存在纯暗窗框
                    has_inner_frame = False
                    for probe in range(off + 1, min(limit, off + 6)):
                        px = probe if is_left else (full_w - 1 - probe)
                        pcol = img_bgr[y1:y2, px]
                        if float(np.std(pcol)) < 6.0 and float(np.mean(pcol)) < 45.0:
                            has_inner_frame = True
                            break
                    if has_inner_frame:
                        trimmed = off + 1
                    else:
                        break
                else:
                    break
            return trimmed

        left = _trim_outer_side(True)
        right = full_w - _trim_outer_side(False)

    # 2. 剔除渲染区内部随机出现的左右黑边 / 灰边 (Pillarbox) 或上下黑边 (Letterbox)
    sub = img_bgr[top:bottom, left:right]
    sh, sw = sub.shape[:2]
    if sw < 60 or sh < 60:
        return (left, top, max(1, sw), max(1, sh))

    def _is_uniform_border_strip(strip: np.ndarray) -> bool:
        """判断一条区域是否为纯黑/纯暗/纯单色的空边框"""
        if strip.size == 0:
            return False
        # 忽略最边缘 1-2px 抗锯齿杂色
        mean_val = float(np.mean(strip))
        std_val = float(np.std(strip))
        # 纯黑或深灰背景（如 MuMu 黑色/深灰空白边框 BGR < 50 且几乎无纹理）
        if std_val < 8.0 and mean_val < 55.0:
            return True
        # 极低方差的纯色填充边
        if std_val < 3.0:
            return True
        return False

    # 2a. 仅当当前画面显著宽于目标长宽比 (例如 9:16 被撑宽产生左右黑边) 时才裁剪左右黑边，
    # 且裁剪量上限不超过多余宽度，避免纯黑加载页或暗色游戏画面被误裁。
    actual_aspect = sw / float(sh)
    expected_aspect = target_aspect if sh >= sw else (1.0 / target_aspect)
    y_s1 = max(0, int(sh * 0.08))
    y_s2 = min(sh, int(sh * 0.92))
    x_s1 = max(0, int(sw * 0.08))
    x_s2 = min(sw, int(sw * 0.92))

    if actual_aspect > expected_aspect + 0.015:
        exp_w = int(round(sh * expected_aspect))
        excess_w = max(0, sw - exp_w)
        max_side_trim = min(int(sw * 0.35), excess_w + 4)

        trim_l = 0
        for x in range(max_side_trim):
            col = sub[y_s1:y_s2, x]
            if float(np.std(col)) < 5.0 and float(np.mean(col)) < 48.0:
                trim_l = x + 1
            else:
                break

        trim_r = 0
        for x in range(max_side_trim):
            col = sub[y_s1:y_s2, sw - 1 - x]
            if float(np.std(col)) < 5.0 and float(np.mean(col)) < 48.0:
                trim_r = x + 1
            else:
                break

        # 防止暗色游戏场景在某一侧过度裁剪：总裁剪量不超过 excess_w + 4
        if trim_l + trim_r > excess_w + 4:
            margin = excess_w // 2
            left_strip = sub[y_s1:y_s2, : max(1, margin - 2)]
            right_strip = sub[y_s1:y_s2, sw - max(1, margin - 2) :]
            if margin >= 4 and _is_uniform_border_strip(left_strip) and _is_uniform_border_strip(right_strip):
                trim_l, trim_r = margin, excess_w - margin
            else:
                trim_l = min(trim_l, margin)
                trim_r = min(trim_r, excess_w - trim_l)

        if trim_l + trim_r > 0 and sw - trim_l - trim_r >= int(sw * 0.35):
            left += trim_l
            right -= trim_r
            sub = img_bgr[top:bottom, left:right]
            sh, sw = sub.shape[:2]

    # 2b. 仅当当前画面显著窄/高于目标长宽比 (产生上下黑边) 时才裁剪上下黑边
    actual_aspect = sw / float(sh)
    if actual_aspect < expected_aspect - 0.015:
        exp_h = int(round(sw / expected_aspect))
        excess_h = max(0, sh - exp_h)
        max_vert_trim = min(int(sh * 0.30), excess_h + 4)

        trim_t = 0
        for y in range(max_vert_trim):
            row = sub[y, x_s1:x_s2]
            if float(np.std(row)) < 5.0 and float(np.mean(row)) < 48.0:
                trim_t = y + 1
            else:
                break

        trim_b = 0
        for y in range(max_vert_trim):
            row = sub[sh - 1 - y, x_s1:x_s2]
            if float(np.std(row)) < 5.0 and float(np.mean(row)) < 48.0:
                trim_b = y + 1
            else:
                break

        if trim_t + trim_b > excess_h + 4:
            margin = excess_h // 2
            top_strip = sub[: max(1, margin - 2), x_s1:x_s2]
            bot_strip = sub[sh - max(1, margin - 2) :, x_s1:x_s2]
            if margin >= 4 and _is_uniform_border_strip(top_strip) and _is_uniform_border_strip(bot_strip):
                trim_t, trim_b = margin, excess_h - margin
            else:
                trim_t = min(trim_t, margin)
                trim_b = min(trim_b, excess_h - trim_t)

        if trim_t + trim_b > 0 and sh - trim_t - trim_b >= int(sh * 0.40):
            top += trim_t
            bottom -= trim_b
            sub = img_bgr[top:bottom, left:right]
            sh, sw = sub.shape[:2]

    # 2c. 居中对称兜底（针对略带浅灰纹理或轻微渐变的对称黑边）
    actual_aspect = sw / float(sh)
    if actual_aspect > expected_aspect + 0.02:
        exp_w = int(round(sh * expected_aspect))
        margin = (sw - exp_w) // 2
        if margin >= 4 and exp_w >= 100:
            left_strip = sub[y_s1:y_s2, : max(1, margin - 2)]
            right_strip = sub[y_s1:y_s2, sw - max(1, margin - 2) :]
            if _is_uniform_border_strip(left_strip) and _is_uniform_border_strip(right_strip):
                left += margin
                right = left + exp_w
    elif actual_aspect < expected_aspect - 0.02:
        exp_h = int(round(sw / expected_aspect))
        margin = (sh - exp_h) // 2
        if margin >= 4 and exp_h >= 100:
            top_strip = sub[: max(1, margin - 2), x_s1:x_s2]
            bot_strip = sub[sh - max(1, margin - 2) :, x_s1:x_s2]
            if _is_uniform_border_strip(top_strip) and _is_uniform_border_strip(bot_strip):
                top += margin
                bottom = top + exp_h

    return (left, top, max(1, right - left), max(1, bottom - top))


class MuMuIPCBackend:
    """
    MuMu 12 官方外部渲染 IPC 后端 (external_renderer_ipc.dll)。
    直接从模拟器显存通道抓取原生 Android 帧缓冲 (例如精确 720x1280) 并注入原生触控事件：
    - 100% 不受 Windows 100%/150%/200% DPI 缩放影响
    - 100% 不受模拟器窗口宽高比错误、左右黑边、标题栏、窗口遮挡影响
    - 截图延迟 < 10ms，远快于桌面截图和 ADB
    """

    def __init__(
        self,
        mumu_root_or_nx_dir: Optional[str] = None,
        vm_index: int = 1,
        target_width: int = 720,
        target_height: int = 1280,
        log=None,
    ):
        self.vm_index = int(vm_index) if str(vm_index).isdigit() else 1
        self.target_width = target_width
        self.target_height = target_height
        self.log = log

        self.dll_path, self.connect_candidates = self._resolve_paths(mumu_root_or_nx_dir)
        self.dll = None
        self.handle = 0
        self.display_id = 0
        self._last_raw_size: Optional[Tuple[int, int]] = None
        self._connected_root: Optional[str] = None

        if self.dll_path:
            self._load_dll()

    @staticmethod
    def _resolve_paths(hint_dir: Optional[str]):
        """定位 external_renderer_ipc.dll 以及 nemu_connect 所需的安装根目录候选"""
        roots = []
        if hint_dir:
            p = os.path.abspath(hint_dir)
            if os.path.isfile(p):
                p = os.path.dirname(p)
            base_name = os.path.basename(p).lower()
            if base_name in ("nx_main", "shell"):
                parent = os.path.dirname(p)
                roots.extend([parent, p])
            else:
                roots.extend([p, os.path.join(p, "nx_main"), os.path.join(p, "shell")])

        dll_candidates = []
        for r in roots:
            dll_candidates.extend([
                os.path.join(r, "sdk", "external_renderer_ipc.dll"),
                os.path.join(r, "nx_main", "sdk", "external_renderer_ipc.dll"),
                os.path.join(r, "shell", "sdk", "external_renderer_ipc.dll"),
            ])

        dll_path = None
        for cand in dll_candidates:
            if os.path.exists(cand):
                dll_path = os.path.abspath(cand)
                break

        connect_candidates = []
        if dll_path:
            # dll 通常位于 <install_root>/nx_main/sdk/external_renderer_ipc.dll
            # 或 <install_root>/shell/sdk/external_renderer_ipc.dll
            sdk_dir = os.path.dirname(dll_path)
            sub_dir = os.path.dirname(sdk_dir)
            install_root = os.path.dirname(sub_dir)
            for c in [install_root, sub_dir]:
                if c not in connect_candidates:
                    connect_candidates.append(c)

        return dll_path, connect_candidates

    def _load_dll(self):
        try:
            # Windows Python 3.8+ 加载依赖同目录或上级目录 DLL 的库时需确保搜索路径
            sub_dir = os.path.dirname(os.path.dirname(self.dll_path))
            if hasattr(os, "add_dll_directory"):
                for d in (os.path.dirname(self.dll_path), sub_dir):
                    if os.path.isdir(d):
                        try:
                            os.add_dll_directory(d)
                        except Exception:
                            pass

            dll = ctypes.CDLL(self.dll_path)
            dll.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
            dll.nemu_connect.restype = ctypes.c_int

            dll.nemu_disconnect.argtypes = [ctypes.c_int]
            dll.nemu_disconnect.restype = None

            dll.nemu_capture_display.argtypes = [
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_void_p,
            ]
            dll.nemu_capture_display.restype = ctypes.c_int

            dll.nemu_input_event_touch_down.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            dll.nemu_input_event_touch_down.restype = ctypes.c_int

            dll.nemu_input_event_touch_up.argtypes = [ctypes.c_int, ctypes.c_int]
            dll.nemu_input_event_touch_up.restype = ctypes.c_int

            if hasattr(dll, "nemu_get_display_id"):
                dll.nemu_get_display_id.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
                dll.nemu_get_display_id.restype = ctypes.c_int

            self.dll = dll
        except Exception as e:
            self.dll = None
            if self.log:
                self.log.debug(f"[MuMuIPC] 加载 external_renderer_ipc.dll 失败: {e}")

    def is_available(self) -> bool:
        return self.dll is not None

    def connect(self) -> bool:
        if not self.dll:
            return False
        if self.handle > 0:
            return True

        for path_cand in self.connect_candidates:
            try:
                h = self.dll.nemu_connect(path_cand, self.vm_index)
                if h > 0:
                    self.handle = h
                    self._connected_root = path_cand
                    if self.log:
                        self.log.info(f"[MuMuIPC] 已连接渲染通道 (VM: {self.vm_index}, 根目录: {path_cand})")
                    return True
            except Exception as e:
                if self.log:
                    self.log.debug(f"[MuMuIPC] nemu_connect({path_cand}, {self.vm_index}) 异常: {e}")
        return False

    def disconnect(self):
        if self.dll and self.handle > 0:
            try:
                self.dll.nemu_disconnect(self.handle)
            except Exception:
                pass
        self.handle = 0

    def capture(self) -> Optional[CaptureResult]:
        if not self.dll:
            return None
        if self.handle <= 0 and not self.connect():
            return None

        for attempt in range(2):
            width = ctypes.c_int(0)
            height = ctypes.c_int(0)
            ret = self.dll.nemu_capture_display(
                self.handle,
                self.display_id,
                0,
                ctypes.byref(width),
                ctypes.byref(height),
                None,
            )
            if ret != 0 or width.value <= 0 or height.value <= 0:
                self.disconnect()
                if attempt == 0 and self.connect():
                    continue
                return None

            w, h = width.value, height.value
            buf_size = w * h * 4
            buf = (ctypes.c_ubyte * buf_size)()
            ret = self.dll.nemu_capture_display(
                self.handle,
                self.display_id,
                buf_size,
                ctypes.byref(width),
                ctypes.byref(height),
                buf,
            )
            if ret != 0:
                self.disconnect()
                if attempt == 0 and self.connect():
                    continue
                return None

            raw_rgba = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
            # MuMu IPC 帧缓冲为底向上（OpenGL 纹理方向），垂直翻转并转为 BGR
            img_bgr = cv2.cvtColor(cv2.flip(raw_rgba, 0), cv2.COLOR_RGBA2BGR)
            self._last_raw_size = (w, h)
            norm_bgr, canon_w, canon_h = _normalize_frame(img_bgr, self.target_width, self.target_height)
            return CaptureResult(
                image_bgr=norm_bgr,
                raw_width=w,
                raw_height=h,
                canonical_width=canon_w,
                canonical_height=canon_h,
                backend_name="mumu_ipc",
            )
        return None

    def click(
        self,
        cx: int,
        cy: int,
        capture_result: Optional[CaptureResult] = None,
        hold_sec: float = 0.04,
    ) -> bool:
        if not self.dll:
            return False
        if self.handle <= 0 and not self.connect():
            return False

        if capture_result is not None:
            raw_w, raw_h = capture_result.raw_width, capture_result.raw_height
            canon_w, canon_h = capture_result.canonical_width, capture_result.canonical_height
        elif self._last_raw_size is not None:
            raw_w, raw_h = self._last_raw_size
            canon_w, canon_h = (
                (self.target_width, self.target_height)
                if raw_h >= raw_w
                else (self.target_height, self.target_width)
            )
        else:
            raw_w, raw_h = self.target_width, self.target_height
            canon_w, canon_h = self.target_width, self.target_height

        tx = max(0, min(raw_w - 1, int(round(cx * raw_w / float(canon_w)))))
        ty = max(0, min(raw_h - 1, int(round(cy * raw_h / float(canon_h)))))

        try:
            r1 = self.dll.nemu_input_event_touch_down(self.handle, self.display_id, tx, ty)
            time.sleep(hold_sec)
            r2 = self.dll.nemu_input_event_touch_up(self.handle, self.display_id)
            if r1 == 0 and r2 == 0:
                if self.log:
                    self.log.debug(f"[MuMuIPC] 原生触控点击: canonical=({cx}, {cy}) -> raw=({tx}, {ty})")
                return True
        except Exception as e:
            if self.log:
                self.log.debug(f"[MuMuIPC] 原生触控异常: {e}")
        return False


class ADBBackend:
    """
    ADB 原生截屏与点击后端 (adb exec-out screencap + adb shell input tap)。
    同样直接操作 Android 原生帧缓冲与坐标系，完全免疫 Windows 缩放与窗口黑边。
    """

    def __init__(
        self,
        mumu_manager_path: Optional[str] = None,
        vm_index: str = "1",
        target_width: int = 720,
        target_height: int = 1280,
        log=None,
    ):
        self.mumu_manager_path = mumu_manager_path
        self.vm_index = str(vm_index) if (vm_index and vm_index != "auto") else "1"
        self.target_width = target_width
        self.target_height = target_height
        self.log = log

        self.adb_exe = self._find_adb(mumu_manager_path)
        self.serial: Optional[str] = None
        self._connected = False
        self._last_raw_size: Optional[Tuple[int, int]] = None

    @staticmethod
    def _find_adb(mumu_manager_path: Optional[str]) -> Optional[str]:
        if mumu_manager_path:
            d = os.path.dirname(mumu_manager_path)
            cand = os.path.join(d, "adb.exe")
            if os.path.exists(cand):
                return cand
        return "adb"

    def _resolve_serial(self) -> Optional[str]:
        if not self.mumu_manager_path or not os.path.exists(self.mumu_manager_path):
            return None
        try:
            res = subprocess.run(
                [self.mumu_manager_path, "info", "-v", self.vm_index],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
            )
            if res.returncode == 0 and res.stdout:
                info = json.loads(res.stdout)
                host = info.get("adb_host_ip") or "127.0.0.1"
                port = info.get("adb_port")
                if port:
                    return f"{host}:{port}"
        except Exception as e:
            if self.log:
                self.log.debug(f"[ADB] 查询 VM ADB 端口失败: {e}")
        return None

    def connect(self) -> bool:
        if not self.adb_exe:
            return False
        serial = self._resolve_serial()
        if not serial:
            return False
        if self._connected and self.serial == serial:
            return True

        try:
            res = subprocess.run(
                [self.adb_exe, "connect", serial],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=8,
            )
            out = (res.stdout or "") + (res.stderr or "")
            if res.returncode == 0 and ("connected" in out.lower() or "already" in out.lower()):
                self.serial = serial
                self._connected = True
                if self.log:
                    self.log.info(f"[ADB] 已连接设备: {serial}")
                return True
        except Exception as e:
            if self.log:
                self.log.debug(f"[ADB] 连接失败: {e}")
        return False

    def capture(self) -> Optional[CaptureResult]:
        if not self.connect() or not self.serial:
            return None

        try:
            # 优先原始 RGBA 帧 (无 PNG 压缩开销，更快)
            res = subprocess.run(
                [self.adb_exe, "-s", self.serial, "exec-out", "screencap"],
                capture_output=True,
                timeout=8,
            )
            data = res.stdout
            if res.returncode == 0 and data and len(data) > 16:
                w, h, _fmt = struct.unpack("<III", data[:12])
                expected_pixels = w * h * 4
                header_len = len(data) - expected_pixels
                if 0 < w <= 4096 and 0 < h <= 4096 and header_len in (12, 16):
                    raw_rgba = np.frombuffer(data, dtype=np.uint8, offset=header_len).reshape((h, w, 4))
                    img_bgr = cv2.cvtColor(raw_rgba, cv2.COLOR_RGBA2BGR)
                    self._last_raw_size = (w, h)
                    norm_bgr, canon_w, canon_h = _normalize_frame(img_bgr, self.target_width, self.target_height)
                    return CaptureResult(
                        image_bgr=norm_bgr,
                        raw_width=w,
                        raw_height=h,
                        canonical_width=canon_w,
                        canonical_height=canon_h,
                        backend_name="adb",
                    )

            # 退回 PNG 截屏
            res = subprocess.run(
                [self.adb_exe, "-s", self.serial, "exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=10,
            )
            if res.returncode == 0 and res.stdout:
                arr = np.frombuffer(res.stdout, dtype=np.uint8)
                img_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img_bgr is not None:
                    h, w = img_bgr.shape[:2]
                    self._last_raw_size = (w, h)
                    norm_bgr, canon_w, canon_h = _normalize_frame(img_bgr, self.target_width, self.target_height)
                    return CaptureResult(
                        image_bgr=norm_bgr,
                        raw_width=w,
                        raw_height=h,
                        canonical_width=canon_w,
                        canonical_height=canon_h,
                        backend_name="adb",
                    )
        except Exception as e:
            self._connected = False
            if self.log:
                self.log.debug(f"[ADB] 截屏异常: {e}")
        return None

    def click(self, cx: int, cy: int, capture_result: Optional[CaptureResult] = None) -> bool:
        if not self.connect() or not self.serial:
            return False

        if capture_result is not None:
            raw_w, raw_h = capture_result.raw_width, capture_result.raw_height
            canon_w, canon_h = capture_result.canonical_width, capture_result.canonical_height
        elif self._last_raw_size is not None:
            raw_w, raw_h = self._last_raw_size
            canon_w, canon_h = (
                (self.target_width, self.target_height)
                if raw_h >= raw_w
                else (self.target_height, self.target_width)
            )
        else:
            raw_w, raw_h = self.target_width, self.target_height
            canon_w, canon_h = self.target_width, self.target_height

        tx = max(0, min(raw_w - 1, int(round(cx * raw_w / float(canon_w)))))
        ty = max(0, min(raw_h - 1, int(round(cy * raw_h / float(canon_h)))))

        try:
            res = subprocess.run(
                [self.adb_exe, "-s", self.serial, "shell", "input", "tap", str(tx), str(ty)],
                capture_output=True,
                timeout=8,
            )
            if res.returncode == 0:
                if self.log:
                    self.log.debug(f"[ADB] 原生点击: canonical=({cx}, {cy}) -> raw=({tx}, {ty})")
                return True
        except Exception as e:
            self._connected = False
            if self.log:
                self.log.debug(f"[ADB] 点击异常: {e}")
        return False


class WindowViewportBackend:
    """
    通用桌面窗口视口标准化后端（兼容雷电模拟器 LDPlayer，也作为 MuMu IPC/ADB 的兜底方案）：
    1. 严格按模拟器进程 PID 定位顶层窗口，再查找内部渲染子窗口 HWND（排除标题栏）
    2. 自动剔除窗口装饰边框及内部随机出现的左右/上下纯色黑边 (Pillarbox/Letterbox)
    3. 将实际手机画面缩放到统一逻辑基准分辨率 (720x1280) 进行模板匹配
    4. 将匹配坐标及点击偏移按比例映射回精确的物理桌面坐标执行鼠标点击
    """

    EXCLUDED_PROCESSES = {
        "antigravity.exe", "code.exe", "cursor.exe", "chrome.exe",
        "msedge.exe", "firefox.exe", "python.exe", "cmd.exe",
        "powershell.exe", "windowsterminal.exe", "tacky-borders.exe",
    }
    PRIORITY_EMU_PROCS = ["mumunxdevice.exe", "nemuplayer.exe", "dnplayer.exe"]
    SECONDARY_EMU_PROCS = ["mumunxmain.exe"]
    RENDER_CHILD_HINTS = ("nemuwin", "renderwindow", "therender", "subwin", "sub")

    def __init__(
        self,
        target_width: int = 720,
        target_height: int = 1280,
        mumu_manager_path: Optional[str] = None,
        vm_index: str = "1",
        log=None,
    ):
        self.target_width = target_width
        self.target_height = target_height
        self.mumu_manager_path = mumu_manager_path
        self.vm_index = str(vm_index) if (vm_index and vm_index != "auto") else "1"
        self.log = log
        self._last_viewport_rect: Optional[Tuple[int, int, int, int]] = None

    def _query_mumu_hwnds(self) -> Tuple[Optional[int], Optional[int]]:
        """通过 MuMuManager info 直接获取目标 VM 精确的 main_wnd 与 render_wnd 句柄"""
        if not self.mumu_manager_path or not os.path.exists(self.mumu_manager_path):
            return None, None
        try:
            res = subprocess.run(
                [self.mumu_manager_path, "info", "-v", self.vm_index],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
            )
            if res.returncode == 0 and res.stdout:
                info = json.loads(res.stdout)
                main_hex = info.get("main_wnd")
                render_hex = info.get("render_wnd")
                main_hwnd = int(main_hex, 16) if main_hex else None
                render_hwnd = int(render_hex, 16) if render_hex else None
                return main_hwnd, render_hwnd
        except Exception as e:
            if self.log:
                self.log.debug(f"[WindowBackend] 查询 MuMuManager 句柄失败: {e}")
        return None, None

    def find_emulator_window(self):
        """严格基于进程 PID 查找模拟器窗口对象 (pygetwindow Window)"""
        try:
            import psutil
            import pygetwindow as gw
            import win32process

            p_pids = set()
            s_pids = set()
            for p in psutil.process_iter(["pid", "name"]):
                pname = (p.info.get("name") or "").lower()
                if pname in self.PRIORITY_EMU_PROCS:
                    p_pids.add(p.info["pid"])
                elif pname in self.SECONDARY_EMU_PROCS:
                    s_pids.add(p.info["pid"])

            all_windows = gw.getAllWindows()
            for pid_set, min_dim in ((p_pids, 100), (s_pids, 200)):
                if not pid_set:
                    continue
                for win in all_windows:
                    if not win.title:
                        continue
                    try:
                        _, win_pid = win32process.GetWindowThreadProcessId(win._hWnd)
                        if win_pid in pid_set:
                            proc_name = psutil.Process(win_pid).name().lower()
                            if proc_name in self.EXCLUDED_PROCESSES:
                                continue
                            if not win.isMinimized and (win.width < min_dim or win.height < min_dim):
                                continue
                            return win
                    except Exception:
                        pass
        except Exception as e:
            if self.log:
                self.log.debug(f"[WindowBackend] 查找模拟器窗口异常: {e}")
        return None

    def _find_render_rect(self, top_hwnd: int) -> Tuple[Tuple[int, int, int, int], bool]:
        """
        尝试定位模拟器内部的 Android 渲染子窗口物理矩形 (left, top, width, height)。
        返回: (rect, has_dedicated_render_child)
        """
        import win32gui

        top_l, top_t, top_r, top_b = win32gui.GetWindowRect(top_hwnd)
        top_w, top_h = max(1, top_r - top_l), max(1, top_b - top_t)

        candidates = []

        def _enum_cb(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                cls = (win32gui.GetClassName(hwnd) or "").lower()
                title = (win32gui.GetWindowText(hwnd) or "").lower()
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                w, h = r - l, b - t
                if w < 150 or h < 150:
                    return True
                # 排除与顶层窗口完全一样大的容器，优先选内部渲染子窗口
                area = w * h
                is_hint = any(k in cls or k in title for k in self.RENDER_CHILD_HINTS)
                is_inner = (t > top_t + 15) or (w < top_w) or (h < top_h)
                if is_hint or (is_inner and area >= top_w * top_h * 0.45):
                    candidates.append((1 if is_hint else 0, area, (l, t, w, h)))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(top_hwnd, _enum_cb, None)
        except Exception:
            pass

        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_rect = candidates[0][2]
            return best_rect, True

        return (top_l, top_t, top_w, top_h), False

    def capture(self) -> Optional[CaptureResult]:
        import win32gui

        render_rect = None
        has_child = False

        # 1. 优先通过 MuMuManager 精确获取该 VM 的 render_wnd / main_wnd，避免误抓 MuMu 主面板
        main_hwnd, render_hwnd = self._query_mumu_hwnds()
        if render_hwnd and win32gui.IsWindow(render_hwnd) and win32gui.IsWindowVisible(render_hwnd):
            l, t, r, b = win32gui.GetWindowRect(render_hwnd)
            if (r - l) >= 100 and (b - t) >= 100:
                render_rect = (l, t, r - l, b - t)
                has_child = True
        elif main_hwnd and win32gui.IsWindow(main_hwnd) and win32gui.IsWindowVisible(main_hwnd):
            render_rect, has_child = self._find_render_rect(main_hwnd)

        # 2. 通用回退（雷电模拟器或 MuMuManager 不可用时按 PID 查找窗口）
        if render_rect is None:
            win = self.find_emulator_window()
            if not win or win.isMinimized:
                return None
            render_rect, has_child = self._find_render_rect(win._hWnd)

        try:
            rx, ry, rw, rh = render_rect
            if rw < 100 or rh < 100:
                return None

            # 钳制到桌面有效范围
            screen_w, screen_h = pyautogui.size()
            cx1 = max(0, rx)
            cy1 = max(0, ry)
            cx2 = min(screen_w, rx + rw)
            cy2 = min(screen_h, ry + rh)
            if cx2 - cx1 < 100 or cy2 - cy1 < 100:
                return None

            shot = pyautogui.screenshot(region=(cx1, cy1, cx2 - cx1, cy2 - cy1))
            raw_bgr = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2BGR)

            # 自动剔除标题栏与左右/上下黑边
            vx, vy, vw, vh = detect_active_viewport(
                raw_bgr,
                target_aspect=self.target_width / float(self.target_height),
                strip_titlebar=not has_child,
            )
            vp_bgr = raw_bgr[vy : vy + vh, vx : vx + vw]
            abs_vp_rect = (cx1 + vx, cy1 + vy, vw, vh)
            self._last_viewport_rect = abs_vp_rect

            norm_bgr, canon_w, canon_h = _normalize_frame(vp_bgr, self.target_width, self.target_height)
            return CaptureResult(
                image_bgr=norm_bgr,
                raw_width=vw,
                raw_height=vh,
                canonical_width=canon_w,
                canonical_height=canon_h,
                backend_name="window",
                viewport_rect=abs_vp_rect,
            )
        except Exception as e:
            if self.log:
                self.log.debug(f"[WindowBackend] 截屏与视口标准化异常: {e}")
            return None

    def click(self, cx: int, cy: int, capture_result: Optional[CaptureResult] = None) -> bool:
        vp_rect = None
        canon_w, canon_h = self.target_width, self.target_height

        if capture_result is not None and capture_result.viewport_rect is not None:
            vp_rect = capture_result.viewport_rect
            canon_w = capture_result.canonical_width
            canon_h = capture_result.canonical_height
        elif self._last_viewport_rect is not None:
            vp_rect = self._last_viewport_rect
        else:
            cap = self.capture()
            if cap and cap.viewport_rect:
                vp_rect = cap.viewport_rect
                canon_w = cap.canonical_width
                canon_h = cap.canonical_height

        if not vp_rect:
            return False

        vp_l, vp_t, vp_w, vp_h = vp_rect
        abs_x = vp_l + int(round(cx * vp_w / float(canon_w)))
        abs_y = vp_t + int(round(cy * vp_h / float(canon_h)))
        pyautogui.click(abs_x, abs_y)
        if self.log:
            self.log.debug(
                f"[WindowBackend] 视口映射点击: canonical=({cx}, {cy}) -> screen=({abs_x}, {abs_y}) "
                f"(viewport={vp_w}x{vp_h} @ {vp_l},{vp_t})"
            )
        return True


class EmulatorScreenController:
    """
    统一模拟器画面采集与点击控制器。
    自动优先级 (capture_mode="auto"):
        1. mumu_ipc  (MuMu 12 官方外部渲染通道，零黑边、无视 Windows DPI 缩放、毫秒级)
        2. adb       (Android 原生 screencap / input tap，零黑边、无视 DPI 缩放)
        3. window    (通用桌面窗口渲染区裁剪 + 黑边剔除 + 720x1280 视口归一化，兼容雷电模拟器)
    """

    def __init__(
        self,
        mumu_manager_path: Optional[str] = None,
        vm_index: str = "1",
        target_width: int = 720,
        target_height: int = 1280,
        capture_mode: str = "auto",
        input_mode: str = "auto",
        log=None,
    ):
        self.target_width = target_width
        self.target_height = target_height
        self.capture_mode = (capture_mode or "auto").lower()
        self.input_mode = (input_mode or "auto").lower()
        self.log = log

        self.mumu_ipc = MuMuIPCBackend(
            mumu_root_or_nx_dir=mumu_manager_path,
            vm_index=int(vm_index) if str(vm_index).isdigit() else 1,
            target_width=target_width,
            target_height=target_height,
            log=log,
        )
        self.adb = ADBBackend(
            mumu_manager_path=mumu_manager_path,
            vm_index=vm_index,
            target_width=target_width,
            target_height=target_height,
            log=log,
        )
        self.window = WindowViewportBackend(
            target_width=target_width,
            target_height=target_height,
            mumu_manager_path=mumu_manager_path,
            vm_index=vm_index,
            log=log,
        )

        self._active_backend: Optional[str] = None
        self._last_capture: Optional[CaptureResult] = None
        self._logged_backend: Optional[str] = None

    @property
    def active_backend(self) -> Optional[str]:
        return self._active_backend

    def _backend_order(self):
        if self.capture_mode in ("mumu_ipc", "ipc"):
            return [("mumu_ipc", self.mumu_ipc)]
        if self.capture_mode == "adb":
            return [("adb", self.adb)]
        if self.capture_mode == "window":
            return [("window", self.window)]
        # auto 模式：优先直连 Android 原生帧缓冲，最后回退到归一化窗口采集
        order = []
        if self.mumu_ipc.is_available():
            order.append(("mumu_ipc", self.mumu_ipc))
        order.append(("adb", self.adb))
        order.append(("window", self.window))
        return order

    def capture(self) -> Optional[CaptureResult]:
        for name, backend in self._backend_order():
            res = backend.capture()
            if res is not None:
                self._active_backend = name
                self._last_capture = res
                if self._logged_backend != name:
                    self._logged_backend = name
                    if self.log:
                        extra = f", viewport={res.viewport_rect}" if res.viewport_rect else ""
                        self.log.info(
                            f"[画面采集] 当前启用后端: {name} | 原始分辨率: {res.raw_width}x{res.raw_height} "
                            f"-> 标准化基准: {res.canonical_width}x{res.canonical_height}{extra}"
                        )
                return res
        return None

    def click(self, cx: int, cy: int, capture_result: Optional[CaptureResult] = None) -> bool:
        cap = capture_result or self._last_capture
        mode = self.input_mode
        if mode == "auto":
            mode = (cap.backend_name if cap else self._active_backend) or "window"

        if mode in ("mumu_ipc", "ipc"):
            if self.mumu_ipc.click(cx, cy, capture_result=cap):
                return True
            # 若 IPC 触控意外失败，优雅回退至 ADB / 窗口点击
            if self.adb.click(cx, cy, capture_result=cap):
                return True
            return self.window.click(cx, cy, capture_result=None)

        if mode == "adb":
            if self.adb.click(cx, cy, capture_result=cap):
                return True
            return self.window.click(cx, cy, capture_result=None)

        return self.window.click(cx, cy, capture_result=cap if (cap and cap.backend_name == "window") else None)

    def close(self):
        self.mumu_ipc.disconnect()
