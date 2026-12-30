# -*- coding: utf-8 -*-
"""
Topaz 星光独立UI —— 不装 ComfyUI、不依赖浏览器,单文件桌面程序
================================================================

直接调用本机已装的 Topaz Video (1.7.1) 引擎:
  超分:  neuroserver.exe --once --filters '[{"model":"slp-26",...}]'
         env TOPAZ_MODEL_STORE=<含 slp26/ 的模型库>
  插帧:  ffmpeg.exe -hwaccel cuvid -filter_complex '...tvai_fi=model=aion-1:...'
         env TVAI_MODEL_DIR=<模型元数据目录>
  收尾:  ffmpeg -c:v copy 合并原视频音轨(aac 192k, +faststart)

UI 为 tkinter(Python 自带),内存占用 ~40MB,无线程阻塞:
任务跑在后台线程,tk 主线程用 root.after 轮询刷新进度/日志。

用法
  python topaz_ui.py            # 源码运行
  python topaz_ui.py --check    # 引擎环境检测(弹窗显示)
  Topaz星光UI.exe               # PyInstaller --onefile --windowed 打包后的成品

本机要点(实测沉淀,勿删):
  - Topaz ffmpeg/ffprobe 是 --disable-decoder=h264/hevc 的定制构建:
    它的 ffprobe -show_streams 对 h264 会段错误 → 探测优先用系统 ffprobe;
    凡用 Topaz ffmpeg 解码的命令(试跑裁剪/插帧)必须带 -hwaccel cuvid。
  - CPU 回退编码用 h264_mf(Topaz ffmpeg 是 LGPL 构建,无 libx264)。
  - 模型库可能在 E:\\ProgramData\\...\\models\\models(GUI 迁移过),按盘符扫。
"""
import copy
import json
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

# PyInstaller --windowed 模式下 stdout/stderr 为 None,必须判空
for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None:
            _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

# 高DPI感知:必须在任何窗口创建前、且越早越好(建窗后再设会坐标错位)
def _enable_dpi_awareness():
    try:
        from ctypes import windll
        try:
            windll.shcore.SetProcessDpiAwareness(1)      # Win8.1+
        except OSError:
            pass                                          # 已由 manifest 设置过
        except Exception:
            try:
                windll.user32.SetProcessDPIAware()        # Vista+ 回退
            except Exception:
                pass
    except Exception:
        pass

_enable_dpi_awareness()

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

if getattr(sys, 'frozen', False):                      # PyInstaller 单文件 exe
    APP_DIR = Path(sys.executable).resolve().parent
    _RUNTIME_DIR = Path(getattr(sys, '_MEIPASS', APP_DIR))   # 单文件解包目录
else:
    APP_DIR = Path(__file__).resolve().parent
    _RUNTIME_DIR = APP_DIR
CONFIG_FILE = APP_DIR / 'config.json'
# sitecustomize 注入包:源码运行在脚本旁,exe 运行在解包目录内(--add-data 内嵌)
SLPTUNE_DIR = _RUNTIME_DIR / 'slptune' if (_RUNTIME_DIR / 'slptune' / 'sitecustomize.py').is_file() \
    else APP_DIR / 'slptune'

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
BELOW_NORMAL_PRIORITY_CLASS = getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)

# ===========================================================================
# 引擎定位
# ===========================================================================

def _registry_install_dir():
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r'Software\Topaz Labs LLC\Topaz Video') as k:
                    val, _ = winreg.QueryValueEx(k, 'InstallDir')
                    if val and Path(val).is_dir():
                        return Path(val)
            except OSError:
                continue
    except Exception:
        pass
    return None


def _cfg_engine():
    try:
        return _load_config().get('engine') or {}
    except Exception:
        return {}


def _engine_tool_candidates(root, name):
    """引擎目录里的工具候选:根目录、bin\\ 子目录(不同 Topaz 版本布局不同)。"""
    p = Path(root)
    return [p / name, p / 'bin' / name]


def _find_tool_in(root, name):
    if not root:
        return None
    for c in _engine_tool_candidates(root, name):
        if c.is_file():
            return c
    return None


def _valid_install(p):
    if not p:
        return False
    p = Path(p)
    return (p / 'neuroserver' / 'neuroserver.exe').is_file() \
        and _find_tool_in(p, 'ffmpeg.exe') is not None


def _valid_model_store(p):
    return bool(p) and ((Path(p) / 'slp26').is_dir() or (Path(p) / 'slp25').is_dir())


def find_install():
    """定位 Topaz Video 安装目录:手动配置优先 → 注册表 → 常见路径。"""
    manual = _cfg_engine().get('install_dir')
    if manual and _valid_install(manual):
        return Path(manual).resolve()
    cands = [_registry_install_dir()]
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    cands += [
        Path(pf) / 'Topaz Labs LLC' / 'Topaz Video',
        Path(r'E:\Program Files\Topaz Labs LLC\Topaz Video'),
        Path(r'D:\Program Files\Topaz Labs LLC\Topaz Video'),
    ]
    for c in cands:
        if c and _valid_install(c):
            return c.resolve()
    return None


def find_model_store():
    """定位 neuroserver 模型库(含 slp26/ 或 slp25/ 子目录):手动配置优先。"""
    manual = _cfg_engine().get('model_store')
    if manual and _valid_model_store(manual):
        return Path(manual).resolve()
    dirs = []
    if INSTALL:
        dirs.append(INSTALL / 'models' / 'models')
    # 盘符必须带根反斜杠拼成绝对路径：Path('E:')/'x' 是"盘符相对路径"，
    # 会按 E 盘当前工作目录解析——进程 cwd 在 E 盘别处时就扫不到真模型库。
    for drive in ('C:', 'D:', 'E:', 'F:'):
        dirs += [
            Path(drive + r'\ProgramData\Topaz Labs LLC\Topaz Video\models\models'),
            Path(drive + r'\ProgramData\Topaz Labs LLC\Topaz Video\models'),
        ]
    for d in dirs:
        if (d / 'slp26').is_dir() or (d / 'slp25').is_dir():
            return d.resolve()
    return None


def find_model_meta():
    """tvai 滤镜的模型元数据目录(含 apo-8.json 等)。"""
    for drive in ('C:', 'D:', 'E:', 'F:'):
        d = Path(drive + r'\ProgramData\Topaz Labs LLC\Topaz Video\models')
        if (d / 'apo-8.json').is_file() or (d / 'aion-1.json').is_file():
            return d.resolve()
    return None


def _nvidia_smi_rows():
    try:
        r = subprocess.run(
            ['nvidia-smi', '--query-gpu=index,name,memory.total,driver_version',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    rows = []
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(',')]
        if len(parts) >= 3 and parts[0].lstrip('-').isdigit():
            try:
                vram_mb = int(re.sub(r'[^\d]', '', parts[2]) or 0)
            except ValueError:
                vram_mb = 0
            rows.append({'driver_idx': int(parts[0]), 'name': parts[1],
                         'vram_mb': vram_mb,
                         'driver_ver': parts[3] if len(parts) > 3 else ''})
    return rows


def refresh_engine():
    """重算引擎全局状态(手动选目录/重置后调用)。"""
    global INSTALL, MODEL_STORE, MODEL_META, GPUS
    INSTALL = find_install()
    MODEL_STORE = find_model_store()
    MODEL_META = find_model_meta()
    GPUS = _nvidia_smi_rows()


INSTALL = None
MODEL_STORE = None
MODEL_META = None
GPUS = []
refresh_engine()

# 编码参数(GPU 与节点包 NS_ENC 一致;Topaz ffmpeg 无 libx264,CPU 用 h264_mf)
NS_ENC_GPU = ('-c:v h264_nvenc -profile:v high -pix_fmt yuv420p -g 30 '
              '-preset p7 -tune hq -rc constqp -qp 18 -rc-lookahead 20 '
              '-spatial_aq 1 -aq-strength 15 -b:v 0 -bf 0')
NS_ENC_CPU = ('-c:v h264_mf -rate_control quality -quality 65 '
              '-pix_fmt yuv420p -g 30 -bf 0')

SLP_MODELS = [('星光 2.6 (推荐)', 'slp-26'),
              ('星光 Mini (低显存/快速)', 'slm'),
              ('Astra', 'astra'),
              ('Astra HQ', 'astrahq'), ('Astra Sharp', 'astrasharp'),
              ('Astra Fast (需Intel核显)', 'astrafast')]
ASTRA_MODELS = ('astra', 'astrahq', 'astrasharp', 'astrafast')
FI_MODELS = [('Aion 补帧 (AI视频推荐)', 'aion-1'), ('Apollo 插帧', 'apo-8'),
             ('Chronos (老版备选)', 'chr-2'), ('Apollo Fast', 'apf-2'),
             ('Chronos Fast', 'chf-3')]
# 界面下拉显示的是名称,引擎要的是 id:选择后把名称翻译回 id(也兼容直接传 id)
SLP_ID = {disp: mid for disp, mid in SLP_MODELS}
FI_ID = {disp: mid for disp, mid in FI_MODELS}
SLP_DISP = {mid: disp for disp, mid in SLP_MODELS}
FI_DISP = {mid: disp for disp, mid in FI_MODELS}

# ---- 自动二次放大:第一遍全部成功后,把成功输出重新入队再做一遍超分(不重复插帧) ----
# key 格式沿用 模型@倍数;第二遍只允许本 UI 已支持的模型。
SECOND_MODELS = [
    ('星光 2.6 2x', 'slp-26@2', 'slp-26', 2.0),
    ('星光 2.6 1x', 'slp-26@1', 'slp-26', 1.0),
    ('星光 Mini 2x', 'slm@2', 'slm', 2.0),
    ('星光 Mini 1x', 'slm@1', 'slm', 1.0),
    ('Astra 2x', 'astra@2', 'astra', 2.0),
    ('Astra 1x', 'astra@1', 'astra', 1.0),
    ('Astra HQ 2x', 'astrahq@2', 'astrahq', 2.0),
    ('Astra HQ 1x', 'astrahq@1', 'astrahq', 1.0),
    ('Astra Sharp 2x', 'astrasharp@2', 'astrasharp', 2.0),
    ('Astra Sharp 1x', 'astrasharp@1', 'astrasharp', 1.0),
    ('Astra Fast 2x', 'astrafast@2', 'astrafast', 2.0),
    ('Astra Fast 1x', 'astrafast@1', 'astrafast', 1.0),
]
SECOND_BY_KEY = {key: (label, model, scale) for label, key, model, scale in SECOND_MODELS}
SECOND_KEY_BY_DISP = {label: key for label, key, _, _ in SECOND_MODELS}
SECOND_DEFAULT_KEY = SECOND_MODELS[0][1]

# ---- 引擎调优(思路源自 skv89/Topaz-SLP-Launcher:PYTHONPATH+sitecustomize
#      在 neuroserver 进程内改 SLP 模块全局变量)。小图实测(144帧 320×240→640×480):
#      原生(块121/tile640-480) 46.2s;块33+封顶2G 94.6s(慢2x,省显存救急);
#      tile 1024 → 显存打满爬行。大输出(≥4MP)时原生块会超显存走 PCIe, 自动策略改按工作集挑档。 ----

TUNE_PRESETS = ['自动 (按显存,推荐)', '原生默认 (不注入)', '保守省显存', '自定义']

# ---- Fast 3 VAE 混合(实验): slp-26 采样 + slf-3 轻量 VAE 编解码 ----
# slp-26 与 slf-3 共用 DiT 权重/latent 空间,但 slp-26 标准 VAE 是 250.6M bf16,
# slf-3 蒸馏 VAE 是 127.1M fp16。slpfastvae.py 在 runner 构建完 VAE 后替换,
# 失败自动回退原生 VAE。需要 Topaz 引擎 20261208.0+ (含 models/slf3)。
FAST_VAE_MODES = [('编码+解码 (推荐)', 'both'), ('仅编码器', 'encoder'), ('仅解码器', 'decoder')]
FAST_VAE_MODE_ID = {d: m for d, m in FAST_VAE_MODES}
FAST_VAE_MODE_DISP = {m: d for d, m in FAST_VAE_MODES}

# ---- 运行模式: 决定给桌面/浏览器留多少显存 ----
# 日常: 浏览器/桌面常驻, 显存预算 = 总显存 − 3.0G(渲染不能把显存占满, 否则浏览器被挤到系统内存);
#       同时 neuroserver/ffmpeg 降为 BelowNormal CPU 优先级, 让路给前台应用。
# 全力: 独占 GPU, 只留 1.0G 给 DWM 合成, 预算 = 总显存 − 1.0G。
# 两种模式都只是"封顶": 手动显存上限比预算小的时候按手动值。
RUN_MODES = ['日常 (浏览器常驻,留显存给桌面)', '全力 (独占 GPU,跑满)']
RUN_DAILY, RUN_FULL = RUN_MODES
RUN_RESERVE_GB = {RUN_DAILY: 3.0, RUN_FULL: 1.0}


def run_budget_gb(run_mode, vram_setting=96, gpu_sel='auto'):
    """本任务实际生效的显存预算(GiB)= min(显存上限(96=不设限→显卡总显存), 总显存 − 模式预留)。"""
    total = gpu_vram_gb(gpu_sel)
    try:
        raw = float(vram_setting)
    except (TypeError, ValueError):
        raw = 96.0
    cap = total if raw >= 90 else min(raw, total)
    reserve = RUN_RESERVE_GB.get(run_mode)
    if reserve:
        cap = min(cap, total - reserve)
    return round(max(4.0, cap), 1)


# ---- 平台目标分辨率 ------------------------------------------------------------
# 对标视频平台画幅:1080p / 2K / 4K 的短边分别为 1080 / 1440 / 2160,
# 统一装进 16:9 平台画幅(横屏 1920×1080/2560×1440/3840×2160,竖屏自动旋转)。
# 按"contain"计算倍率:只保证不超出平台画幅、不拉伸、不浪费像素;
# 非 16:9 源片(如 768×1376)不会为了凑短边而把长边顶出 3840。
RESOLUTION_TARGETS = {'1080p': 1080, '2k': 1440, '4k': 2160}
RESOLUTION_LABELS = {'1080p': '1080p', '2k': '2K', '4k': '4K'}


def resolution_short_side(target):
    """目标参数既支持预设名('1080p'/'2k'/'4k'),也支持短边像素(1080/1440/2160)。"""
    if isinstance(target, (int, float)):
        return int(target)
    key = str(target).strip().lower()
    if key not in RESOLUTION_TARGETS:
        raise ValueError(f'未知目标分辨率: {target}')
    return RESOLUTION_TARGETS[key]


def platform_target_frame(target, width, height):
    """按源片横竖屏返回平台 16:9 目标画幅 (宽, 高)。"""
    short = resolution_short_side(target)
    long = int(round(short * 16 / 9 / 2)) * 2
    return (long, short) if width >= height else (short, long)


def resolution_scale(target, width, height):
    """计算目标分辨率的倍率与输出尺寸。
    返回 (scale, out_w, out_h, frame_w, frame_h, note)。
    采用 contain 适配:倍率=min(画幅宽/源宽, 画幅高/源高),保留 4 位小数向下取整,
    避免四舍五入后超出平台标准画幅;源片已达标取 1x,超过引擎上限取 4x。"""
    if not width or not height or width <= 0 or height <= 0:
        raise ValueError('无效的输入分辨率')
    fw, fh = platform_target_frame(target, width, height)
    s = min(fw / float(width), fh / float(height))
    note = ''
    if s <= 1.0 + 1e-9:
        s, note = 1.0, '源片已达目标,取 1x'
    elif s > 4.0:
        s, note = 4.0, '目标需 >4x,取引擎上限 4x'
    else:
        s = math.floor(s * 10000) / 10000
    ow = int(round(width * s / 2)) * 2
    oh = int(round(height * s / 2)) * 2
    # 双偶对齐可能多 2px;若越过平台画幅,回退一档到画幅内
    while (ow > fw or oh > fh) and s > 1.0:
        s = round(max(1.0, s - 0.0001), 4)
        ow = int(round(width * s / 2)) * 2
        oh = int(round(height * s / 2)) * 2
    return s, ow, oh, fw, fh, note


# ---- 自动调优的工作集估算 ----
# 2026-12-19 RTX 5080 16G 实测: 输出 2062x3764(7.8MP) + 原生 121 帧时间块, 引擎实际占用 ≈26GiB
# (专用 14GiB + WDDM 共享/系统内存 12GiB) → Bus Interface Load 100%, GPU 显示 99% 但只有 74W/21% TDP,
# 8 小时里 VAE 编解码占 83%、DiT 只占 17%。所以"原生块 121"只在输出小/卡大时装得下才最快。
# 拟合: 工作集GiB ≈ 1.5(模型/固定) + 0.0275 × 输出百万像素 × 时间块帧数, 再留 15% 安全余量。
SLP_TUNE_BASE_GB = 1.5
SLP_TUNE_GB_PER_FRAME_MPX = 0.0275
SLP_TUNE_SAFETY = 1.15
# 自动档时间块上限(4n+1):低分辨率时在模式预算内主动放大时间块占显存,
# 而不是一律退回原生 121 让全力/日常模式空着显存。
SLP_TUNE_CHUNK_MAX = 241
# 各档注入参数(块必须 4n+1)
_TUNE_TIER = {
    49: {'PIX_CHUNK': 49},                                              # VAE 上限按预算在下面补
    33: {'PIX_CHUNK': 33, 'ENC_TILE': 512, 'ENC_OVERLAP': 64,
         'DEC_TILE': 384, 'DEC_OVERLAP': 48},
    0:  {'PIX_CHUNK': 33, 'VAE_CONV_MAX_MEM': 3,                         # 33 也装不下 → 最保守
         'ENC_TILE': 384, 'ENC_OVERLAP': 48, 'DEC_TILE': 288, 'DEC_OVERLAP': 36},
}


def _tune_need_gb(out_mpx, chunk):
    return (SLP_TUNE_BASE_GB + SLP_TUNE_GB_PER_FRAME_MPX * out_mpx * chunk) * SLP_TUNE_SAFETY


def _fit_chunk_for_budget(vram, out_mpx):
    """按模式生效显存预算选最大可用时间块(4n+1, 5~241)。
    低分辨率也主动用预算放大块,全力 vs 日常会得到不同块大小;
    绝不超出预算估算(含 15% 安全余量)。"""
    if not out_mpx or out_mpx <= 0:
        return None
    raw = (vram / SLP_TUNE_SAFETY - SLP_TUNE_BASE_GB) / \
          (SLP_TUNE_GB_PER_FRAME_MPX * out_mpx)
    chunk = min(SLP_TUNE_CHUNK_MAX, int(raw))
    if chunk < 5:
        return 5
    chunk = ((chunk - 1) // 4) * 4 + 1
    return max(5, min(SLP_TUNE_CHUNK_MAX, chunk))


def _tune_tier(vram, out_mpx):
    """已知输出面积:按模式生效预算挑最大安全时间块。
    旧版 121 装得下就返回原生,导致低分辨率(1080p/2K)只占 7~10G,
    全力与日常几乎无差;现在在预算内放大块(可达 241),低分辨率也能吃满对应预算。"""
    chunk = _fit_chunk_for_budget(vram, out_mpx)
    if chunk is None:
        return None
    if chunk >= 121:
        if chunk == 121:
            return None                         # 恰好原生块,不注入
        return {'PIX_CHUNK': chunk, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4))}
    if chunk >= 49:
        return {'PIX_CHUNK': chunk, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4))}
    if chunk >= 33:
        return {'PIX_CHUNK': chunk, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4)),
                'ENC_TILE': 512, 'ENC_OVERLAP': 64,
                'DEC_TILE': 384, 'DEC_OVERLAP': 48}
    return {'PIX_CHUNK': chunk, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4)),
            'ENC_TILE': 384, 'ENC_OVERLAP': 48,
            'DEC_TILE': 288, 'DEC_OVERLAP': 36}


def tune_settings(preset, custom=None, gpu_sel='auto', vram_setting=96, out_mpx=None):
    """返回注入 env dict;None=不注入(原生)。
    自动策略: 已知输出面积时按工作集估算挑档(121→49→33, 见上);不知道输出尺寸(CLI 早期调用)
    时沿用按显存档位分档。"""
    vram = float(vram_setting) if vram_setting and float(vram_setting) < 90 \
        else gpu_vram_gb(gpu_sel)
    if preset == '自动 (按显存,推荐)':
        if out_mpx:
            return _tune_tier(vram, out_mpx)
        if vram >= 14:
            return None
        if vram >= 10:
            return {'PIX_CHUNK': 49, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4))}
        if vram >= 8:
            return {'PIX_CHUNK': 33, 'VAE_CONV_MAX_MEM': max(2, int(vram - 4)),
                    'ENC_TILE': 512, 'ENC_OVERLAP': 64,
                    'DEC_TILE': 384, 'DEC_OVERLAP': 48}
        return {'PIX_CHUNK': 33, 'VAE_CONV_MAX_MEM': 3,
                'ENC_TILE': 384, 'ENC_OVERLAP': 48,
                'DEC_TILE': 288, 'DEC_OVERLAP': 36}
    if preset == '原生默认 (不注入)':
        return None
    if preset == '保守省显存':
        return {'PIX_CHUNK': 33, 'VAE_CONV_MAX_MEM': max(2, int(vram * 0.4)),
                'ENC_TILE': 512, 'ENC_OVERLAP': 64,
                'DEC_TILE': 384, 'DEC_OVERLAP': 48}
    # 自定义
    c = custom or {}
    out = {}
    if c.get('chunk'):
        out['PIX_CHUNK'] = int(c['chunk'])
    if c.get('conv'):
        out['VAE_CONV_MAX_MEM'] = int(c['conv'])
    if c.get('enc_tile'):
        out['ENC_TILE'] = int(c['enc_tile'])
        if c.get('enc_overlap'):
            out['ENC_OVERLAP'] = int(c['enc_overlap'])
    if c.get('dec_tile'):
        out['DEC_TILE'] = int(c['dec_tile'])
        if c.get('dec_overlap'):
            out['DEC_OVERLAP'] = int(c['dec_overlap'])
    return out or None


def _ensure_slptune_path(env):
    """把 slptune 目录放进子进程 PYTHONPATH(不重复追加)。"""
    p = str(SLPTUNE_DIR)
    old = env.get('PYTHONPATH') or ''
    parts = [x for x in old.split(os.pathsep) if x]
    if p not in parts:
        env['PYTHONPATH'] = p + (os.pathsep + old if old else '')
    return True


def _apply_tune_env(env, settings):
    """把 tune_settings 结果写进子进程 env(PYTHONPATH + SLPTUNE_*)。"""
    if not settings or not (SLPTUNE_DIR / 'sitecustomize.py').is_file():
        return False
    _ensure_slptune_path(env)
    m = {'PIX_CHUNK': 'SLPTUNE_PIX_CHUNK', 'PIX_OVERLAP': 'SLPTUNE_PIX_OVERLAP',
         'VAE_CONV_MAX_MEM': 'SLPTUNE_VAE_CONV_MAX_MEM',
         'ENC_TILE': 'SLPTUNE_ENC_TILE', 'ENC_OVERLAP': 'SLPTUNE_ENC_OVERLAP',
         'DEC_TILE': 'SLPTUNE_DEC_TILE', 'DEC_OVERLAP': 'SLPTUNE_DEC_OVERLAP',
         'ENC_TILED': 'SLPTUNE_ENC_TILED', 'DEC_TILED': 'SLPTUNE_DEC_TILED'}
    for k, v in settings.items():
        env[m[k]] = str(v)
    return True


_FASTVAE_ENV_KEYS = (
    'SLPTUNE_FAST_VAE', 'SLPTUNE_FAST_VAE_MODE',
    'SLPTUNE_FAST_VAE_DESOFT', 'SLPTUNE_FAST_VAE_DESOFT_SIGMA',
    'SLPTUNE_FAST_VAE_DESOFT_THRESH', 'SLPTUNE_VAE_NO_OFFLOAD',
)


def _clear_fast_vae_env(env):
    for k in _FASTVAE_ENV_KEYS:
        env.pop(k, None)


def _apply_fast_vae_env(env, fv):
    """把 Fast VAE 混合配置写进子进程 env。返回 (ok, detail)。
    与调优注入共用 slptune/sitecustomize.py → slpfastvae.py,不向引擎目录写 .pth。"""
    if not fv or not fv.get('enabled'):
        return False, '未启用'
    if not (SLPTUNE_DIR / 'sitecustomize.py').is_file() \
            or not (SLPTUNE_DIR / 'slpfastvae.py').is_file():
        return False, '缺少 slptune/slpfastvae.py 注入组件'
    mode = str(fv.get('mode') or 'both').strip().lower()
    if mode not in ('both', 'encoder', 'decoder'):
        mode = 'both'
    _ensure_slptune_path(env)
    env['SLPTUNE_FAST_VAE'] = '1'
    env['SLPTUNE_FAST_VAE_MODE'] = mode
    if fv.get('desoft_on'):
        amt = max(0.0, min(1.0, float(fv.get('desoft') or 0.0)))
        sigma = max(0.3, min(6.0, float(fv.get('sigma') or 1.2)))
        thresh = max(0.0, float(fv.get('thresh') or 0.0))
        env['SLPTUNE_FAST_VAE_DESOFT'] = f'{amt:.3f}'
        env['SLPTUNE_FAST_VAE_DESOFT_SIGMA'] = f'{sigma:.3f}'
        env['SLPTUNE_FAST_VAE_DESOFT_THRESH'] = f'{thresh:.4f}'
        detail = f'模式={mode} | 解码柔化={amt:.2f} σ={sigma:.2f} 阈值={thresh:.3f}'
    else:
        for k in ('SLPTUNE_FAST_VAE_DESOFT', 'SLPTUNE_FAST_VAE_DESOFT_SIGMA',
                  'SLPTUNE_FAST_VAE_DESOFT_THRESH'):
            env.pop(k, None)
        detail = f'模式={mode} | 解码柔化=关闭'
    if fv.get('no_offload'):
        env['SLPTUNE_VAE_NO_OFFLOAD'] = '1'
        detail += ' | 禁止 VAE offload'
    else:
        env.pop('SLPTUNE_VAE_NO_OFFLOAD', None)
    return True, detail


# ---- 调优可注入性验证(任意机器一键测试 + 首跑自检 + 签名缓存) -----------------

def _engine_sig():
    """引擎指纹:neuroserver.exe + slp25 模块 .pyd 的大小/修改时间哈希。
    Topaz 升级(换引擎/换模型模块)后签名变化 → 缓存失效需重验。"""
    if not INSTALL:
        return ''
    h = hashlib.sha256()
    paths = [INSTALL / 'neuroserver' / 'neuroserver.exe']
    slp = INSTALL / 'neuroserver' / 'models' / 'slp25'
    if slp.is_dir():
        paths += sorted(slp.glob('*.pyd'))
    for p in paths:
        try:
            st = p.stat()
            h.update(f'{p.name.lower()}:{st.st_size}:{int(st.st_mtime)};'.encode())
        except OSError:
            h.update(p.name.lower().encode())
    return h.hexdigest()[:16]


def get_tune_cache():
    """返回 (ok, module, checked_at) 或 None(未验证/签名不符)。"""
    c = _load_config().get('tune_check') or {}
    if c.get('sig') and c['sig'] == _engine_sig():
        return c
    return None


def set_tune_cache(ok, module=''):
    cfg = _load_config()
    cfg['tune_check'] = {'ok': bool(ok), 'module': module or '',
                         'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
                         'sig': _engine_sig()}
    _save_config(cfg)


def verify_tune(log=print):
    """注入实测:生成 6 帧小片→带注入跑一次真 neuroserver→看 [slp-tune] applied。
    返回 (ok, detail)。任意机器可跑(引擎须已被检测到);约 1 分钟(主要是模型加载)。"""
    if not (INSTALL and MODEL_STORE):
        return False, '引擎不完整,无法测试'
    if not (SLPTUNE_DIR / 'sitecustomize.py').is_file():
        return False, '缺少 slptune 注入组件'
    ff, _ = _ff()
    tmp = Path(os.environ.get('TEMP') or '.') / f'_tunechk_{uuid.uuid4().hex[:6]}'
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        clip = tmp / 'in.mp4'
        r = subprocess.run(
            [ff, '-y', '-v', 'error', '-f', 'lavfi',
             '-i', 'testsrc2=size=320x240:rate=12:duration=0.5',
             '-c:v', 'h264_nvenc', '-qp', '18', '-pix_fmt', 'yuv420p', str(clip)],
            capture_output=True, text=True, timeout=120,
            creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0 or not clip.is_file():
            r = subprocess.run(
                [ff, '-y', '-v', 'error', '-f', 'lavfi',
                 '-i', 'testsrc2=size=320x240:rate=12:duration=0.5',
                 '-c:v', 'h264_mf', '-rate_control', 'quality', '-quality', '65',
                 '-pix_fmt', 'yuv420p', str(clip)],
                capture_output=True, text=True, timeout=120,
                creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0 or not clip.is_file():
                return False, '测试片生成失败: ' + (r.stderr or '')[-200:]

        env = _env_common()
        ns_dir = INSTALL / 'neuroserver'
        env['PATH'] = str(INSTALL) + os.pathsep + str(ns_dir) + os.pathsep + env.get('PATH', '')
        env['TOPAZ_MODEL_STORE'] = str(MODEL_STORE)
        env['PYTHONPATH'] = str(SLPTUNE_DIR)
        env['SLPTUNE_PIX_CHUNK'] = '33'          # 探针值,与原生 121 区分
        out = tmp / 'out.mp4'
        cmd = [str(ns_dir / 'neuroserver.exe'), '--once',
               '--input-path', str(clip), '--output-path', str(out),
               '--start-frame-idx', '0', '--end-frame-idx', '6',
               '--max-gpu-mem', '96',
               '--filters', '[{"model": "slp-26", "enhancement_strength": 1.0, "softness": 1}]',
               '--output-width', '320', '--output-height', '240',
               '--upscale-factor', '1.0',
               '--ffmpeg-encoding', NS_ENC_GPU]
        proc = subprocess.Popen(cmd, env=env, cwd=str(ns_dir),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding='utf-8', errors='replace',
                                creationflags=CREATE_NO_WINDOW)
        applied_line, module = '', ''
        for line in proc.stdout:
            line = line.rstrip()
            if '[slp-tune]' in line:
                log('[测试] ' + line)
                if 'applied' in line:
                    applied_line = line
                    m = re.search(r'module=([^\)]+)', line)
                    module = m.group(1) if m else ''
        proc.wait()
        if applied_line:
            set_tune_cache(True, module)
            return True, f'注入生效 ({module or "SLP模块"})'
        if proc.returncode != 0:
            return False, f'neuroserver 运行失败 (exit {proc.returncode}),见日志'
        set_tune_cache(False)
        return False, '引擎跑通但注入未生效(模块契约不匹配,已按原生跑)'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def fast_vae_supported():
    """当前引擎是否带 slf3 模块(Topaz 20261208.0+ 才有 Fast 3 VAE 可替换)。"""
    if not INSTALL:
        return False
    ns = INSTALL / 'neuroserver'
    if not (ns / 'Lib' / 'site-packages').is_dir():
        return False
    models = ns / 'models'
    if (models / 'slf3').is_dir():
        return True
    try:
        return any(p.name.lower().startswith('slf3') for p in models.iterdir())
    except OSError:
        return False


def engine_status():
    ff, fp = _ff()
    return {
        'install': str(INSTALL) if INSTALL else None,
        'neuroserver': str(INSTALL / 'neuroserver' / 'neuroserver.exe') if INSTALL else None,
        'ffmpeg': ff or None,
        'ffprobe': fp or None,
        'model_store': str(MODEL_STORE) if MODEL_STORE else None,
        'slp26_ready': bool(MODEL_STORE and (MODEL_STORE / 'slp26').is_dir()),
        'model_meta': str(MODEL_META) if MODEL_META else None,
        'fast_vae_engine': bool(fast_vae_supported()),
        'fast_vae_component': bool((SLPTUNE_DIR / 'slpfastvae.py').is_file()),
        'gpus': GPUS,
        'errors': _engine_errors(),
        'ok': bool(INSTALL and MODEL_STORE and MODEL_META),
    }


def _engine_errors():
    errs = []
    if not INSTALL:
        errs.append('未找到 Topaz Video 安装目录(需要 neuroserver\\neuroserver.exe 与 ffmpeg.exe,ffmpeg.exe 可在根目录或 bin\\)')
    else:
        if not MODEL_STORE:
            errs.append('未找到模型库(需含 slp26/ 的 models\\models 目录,先在 Topaz GUI 下载过星光模型)')
        if not MODEL_META:
            errs.append('未找到 tvai 模型元数据目录(C:/ProgramData/Topaz Labs LLC/Topaz Video/models)')
    return errs


# ===========================================================================
# 探测 / ffmpeg 基础
# ===========================================================================

def _ff():
    """返回 (ffmpeg, ffprobe) 路径:优先引擎根目录/bin,再回退系统 PATH。"""
    ff = _find_tool_in(INSTALL, 'ffmpeg.exe') if INSTALL else None
    fp = _find_tool_in(INSTALL, 'ffprobe.exe') if INSTALL else None
    ff = ff or shutil.which('ffmpeg') or ''
    fp = fp or shutil.which('ffprobe') or ''
    return str(ff), str(fp)


def _probe_candidates():
    """ffprobe 候选 (来源标签, 路径): 系统 ffprobe(完整构建)优先, Topaz ffprobe 兜底。
    Topaz ffprobe 是 --disable-decoder=h264/hevc 的定制构建,实测
    -show_streams 对 h264 会段错误,所以只做最后回退。"""
    cands = []
    sysp = shutil.which('ffprobe')
    if sysp:
        sysp = Path(sysp).resolve()
        if not (INSTALL and str(sysp).lower().startswith(str(INSTALL).lower())):
            cands.append(('系统ffprobe(PATH)', str(sysp)))
    if INSTALL:
        for fp in _engine_tool_candidates(INSTALL, 'ffprobe.exe'):
            if fp.is_file():
                cands.append(('Topaz ffprobe', str(fp)))
    return cands


def _ffmpeg_parse_candidates():
    """可用于 `ffmpeg -i` 解析的候选 (来源标签, 路径): Topaz ffmpeg 优先, 系统兜底。"""
    cands = []
    if INSTALL:
        for fp in _engine_tool_candidates(INSTALL, 'ffmpeg.exe'):
            if fp.is_file():
                label = 'Topaz ffmpeg' if fp.parent == INSTALL else 'Topaz ffmpeg (bin)'
                cands.append((label, str(fp)))
    sysf = shutil.which('ffmpeg')
    if sysf:
        sysf = str(Path(sysf).resolve())
        if not (INSTALL and sysf.lower().startswith(str(INSTALL).lower())):
            cands.append(('系统ffmpeg(PATH)', sysf))
    return cands


_ERR_HINT_RE = re.compile(
    r'Error|error|Invalid|No such|moov|Permission|not found|Corrupt|Unknown format|exists')


def _ffmpeg_err_hint(err):
    """从 ffmpeg/ffprobe stderr 里挑最有信息量的一行(错误关键词优先)。"""
    lines = [l.strip() for l in err.splitlines() if l.strip()]
    hint = next((l for l in lines if _ERR_HINT_RE.search(l)), '')
    if not hint and lines:
        hint = lines[-1]
    return hint[:160]


def _run_capture(cmd, timeout=60, log=None, tag=''):
    """运行子进程并捕获输出,永不返回 None。

    要点: stdin=DEVNULL —— 无控制台的 --windowed exe 里 stdin 句柄无效,
    子进程继承后可能静默失败(stdout/stderr 全空);显式给 DEVNULL 断开继承。
    若捕获结果两个流全空,再用二进制模式重试一次(排除 text 管道层怪问题)。
    返回 (rc, out, err) —— 全是 str。"""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, errors='replace', timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        rc, out, err = r.returncode, r.stdout or '', r.stderr or ''
    except subprocess.TimeoutExpired:
        raise
    except Exception as e:
        if log:
            log(f'[探测]{tag} 启动失败: {type(e).__name__}: {str(e)[:120]}')
        raise
    if not out and not err:
        try:
            r2 = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, creationflags=CREATE_NO_WINDOW)
            out = (r2.stdout or b'').decode('utf-8', 'replace')
            err = (r2.stderr or b'').decode('utf-8', 'replace')
            rc = r2.returncode
            if log:
                log(f'[探测]{tag} 捕获全空,二进制重试: rc={rc} '
                    f'out={len(out)}B err={len(err)}B')
        except Exception as e:
            if log:
                log(f'[探测]{tag} 二进制重试失败: {type(e).__name__}: {str(e)[:120]}')
    return rc, out, err


def _log_head(log, tag, err, n=3):
    """调试日志: 打印 stderr 前几行(截断)。"""
    if not log:
        return
    lines = [l.strip() for l in err.splitlines() if l.strip()]
    if not lines:
        log(f'[探测]{tag} stderr 为空')
        return
    for l in lines[:n]:
        log(f'[探测]{tag} | {l[:120]}')
    if len(lines) > n:
        log(f'[探测]{tag} …(共{len(lines)}行)')


def _probe_ffmpeg_fallback(path, log=None):
    """ffprobe 全部不可用时,解析 `ffmpeg -i` 的 stderr 拿基本信息。
    尝试所有候选,返回 (info, 使用的候选名);全部失败抛带明细的报错。"""
    attempts = []
    for name, ff in _ffmpeg_parse_candidates():
        if log:
            log(f'[探测]{name} 尝试 ffmpeg -i 解析: {ff}')
        try:
            rc, out, err = _run_capture([ff, '-hide_banner', '-i', str(path)],
                                        timeout=60, log=log, tag=f'[{name}]')
        except Exception as e:
            attempts.append(f'{name}:无法启动({type(e).__name__})')
            continue
        if log:
            log(f'[探测][{name}] rc={rc} out={len(out)}B err={len(err)}B')
            _log_head(log, f'[{name}]', err)
        err = err or ''
        # 注意: Topaz ffmpeg 会打警告行 "...(Video: h264...)", 不能选它 —— 优先取 Stream 行
        vline = next((l for l in err.splitlines()
                      if l.strip().startswith('Stream') and 'Video:' in l), '')
        if not vline:
            vline = next((l for l in err.splitlines() if 'Video:' in l), '')
        m = re.search(r'(\d{2,5})x(\d{2,5})', vline) if vline else None
        if not vline or not m:
            hint = _ffmpeg_err_hint(err)
            attempts.append(f'{name}: 无视频流' + (f' —— {hint}' if hint else ''))
            continue
        dur = 0.0
        md = re.search(r'Duration:\s*(\d+):(\d+):(\d+\.?\d*)', err)
        if md:
            dur = int(md.group(1)) * 3600 + int(md.group(2)) * 60 + float(md.group(3))
        fps = 0.0
        mf = re.search(r'([\d.]+)\s*fps', vline) or re.search(r'([\d.]+)\s*tbr', vline)
        if mf:
            fps = float(mf.group(1))
        frames = int(round(dur * fps)) if fps > 0 and dur > 0 else 0
        return ({'width': int(m.group(1)), 'height': int(m.group(2)),
                 'fps': fps, 'frames': frames, 'duration': round(dur, 2),
                 'has_audio': any(l.strip().startswith('Stream') and 'Audio:' in l
                                  for l in err.splitlines()),
                 'audio_codec': '', 'vcodec': ''},
                name)
    if attempts:
        raise RuntimeError('全部候选失败 → ' + '; '.join(attempts))
    raise RuntimeError('机器上没有任何 ffmpeg(引擎目录未定位到,PATH 里也没有)')


def probe_video(path, log=None):
    """返回 dict: width,height,fps,frames,duration,has_audio,audio_codec,vcodec。
    探测链: 系统 ffprobe → Topaz ffprobe → ffmpeg -i 解析(Topaz/系统)。
    log 可传回调,逐级打印调试日志(命令/返回码/输出大小/stderr 原文)。"""
    info, tried = None, []
    for tag, ffprobe in _probe_candidates():
        tried.append(tag)
        try:
            if log:
                log(f'[探测]{tag} 尝试: {ffprobe}')
            rc, out, err = _run_capture(
                [ffprobe, '-v', 'error', '-show_streams', '-show_format',
                 '-of', 'json', str(path)],
                timeout=60, log=log, tag=f'[{tag}]')
            if log:
                log(f'[探测][{tag}] rc={rc} stdout={len(out)}B stderr={len(err)}B')
                if rc != 0 or not out.strip():
                    _log_head(log, f'[{tag}]', err)
            if rc != 0 or not (out or '').strip():
                hint = _ffmpeg_err_hint(err or '')
                tried[-1] += '(不可用/崩溃' + (f'({hint[:80]})' if hint else '') + ')'
                continue
            info = json.loads(out or '{}')
            if log:
                log(f'[探测]{tag} ✓ 解析成功')
            break
        except Exception as e:
            tried[-1] += f'(异常{type(e).__name__}: {str(e)[:120]})'
            if log:
                log(f'[探测]{tag} 异常: {type(e).__name__}: {str(e)[:160]}')
            continue
    if info is None:
        try:
            info, _used = _probe_ffmpeg_fallback(path, log=log)
            if log:
                log(f'[探测] ffmpeg -i 解析成功(候选: {_used})')
            return info            # -i 解析结果已是最终格式,直接返回
        except RuntimeError as e:
            msg = ('探测失败 —— 已依次尝试: ' + ('、'.join(tried) if tried else '(无 ffprobe 候选)')
                   + '、ffmpeg -i 解析(' + str(e) + ')。'
                   '修复: ① 点「引擎设置…」确认 Topaz 安装目录正确; '
                   '② 或安装 ffmpeg 到 PATH(winget install ffmpeg)后重启本程序')
            if re.search(r'Invalid data|moov|Corrupt|Unknown format', str(e)):
                msg += ('。另: 该文件可能不是视频文件、尚未下载/生成完成(缺 mp4 头),'
                        '或已损坏 —— 换个完整视频试试')
            raise RuntimeError(msg) from None

    vs = [s for s in info.get('streams', []) if s.get('codec_type') == 'video']
    as_ = [s for s in info.get('streams', []) if s.get('codec_type') == 'audio']
    if not vs:
        raise RuntimeError('文件里没有视频流')
    v = vs[0]
    fps = v.get('avg_frame_rate') or v.get('r_frame_rate') or '0/1'
    try:
        num, den = fps.split('/')
        fps_v = float(num) / float(den) if float(den) else 0.0
    except Exception:
        fps_v = 0.0
    dur = 0.0
    try:
        dur = float(v.get('duration') or info.get('format', {}).get('duration') or 0)
    except Exception:
        pass
    frames = 0
    try:
        frames = int(v.get('nb_frames') or 0)
    except Exception:
        pass
    if frames <= 0 and fps_v > 0 and dur > 0:
        frames = int(round(dur * fps_v))
    if frames <= 0:
        for _tag, ffprobe in _probe_candidates():
            try:
                rc2, out2, _e2 = _run_capture(
                    [ffprobe, '-v', 'error', '-count_packets', '-select_streams', 'v:0',
                     '-show_entries', 'stream=nb_read_packets', '-of', 'csv=p=0', str(path)],
                    timeout=600, log=log, tag=f'[{_tag}/count]')
                if rc2 == 0 and (out2 or '').strip():
                    frames = int(out2.strip().split(',')[0])
                    break
            except Exception:
                continue
    return {'width': int(v['width']), 'height': int(v['height']),
            'fps': round(fps_v, 3), 'frames': frames, 'duration': round(dur, 2),
            'has_audio': bool(as_),
            'audio_codec': as_[0].get('codec_name') if as_ else '',
            'vcodec': v.get('codec_name', '')}


def _env_common():
    env = os.environ.copy()
    for k in ('CUDA_VISIBLE_DEVICES', 'HIP_VISIBLE_DEVICES',
              'ASCEND_RT_VISIBLE_DEVICES'):
        env.pop(k, None)
    return env


# ===========================================================================
# 任务引擎(后台线程跑,tk 主线程轮询)
# ===========================================================================

class Job:
    active = None
    _lock = threading.Lock()

    def __init__(self, params):
        self.id = uuid.uuid4().hex[:8]
        self.params = params
        self.status = 'running'          # running / done / error / cancelled
        self.steps = []                  # {name,status,pct,note,t0}
        self.log = deque(maxlen=3000)
        self.output = None
        self.error = None
        self.info = None
        # 多文件队列(动态:运行中可继续追加,worker 加锁消费)
        _init_inputs = list(params.get('inputs') or [])
        if not _init_inputs and params.get('input'):
            _init_inputs = [params['input']]
        self.pending = _init_inputs
        self.pending_lock = threading.Lock()
        self.idx = 0                     # 已取出的文件数(0 基计数)
        self.total = max(1, len(self.pending))
        self.current_file = ''
        self.queue_done = []             # [(全路径, 'done'/'failed'/'cancelled')]
        self.t0 = time.time()
        self.t_end = None
        self.procs = []
        self.cancelled = False
        # 任务日志落盘:logs/job_<日期_时间>_<id>.log(界面重启/程序退出后仍可查)
        self.log_path = None
        self._logf = None
        try:
            _ld = APP_DIR / 'logs'
            _ld.mkdir(parents=True, exist_ok=True)
            self.log_path = _ld / f'job_{datetime.now().strftime("%Y%m%d_%H%M%S")}_{self.id}.log'
            self._logf = open(self.log_path, 'w', encoding='utf-8')
        except Exception:
            self.log_path = None

    def logf(self, msg):
        line = f'[{datetime.now().strftime("%H:%M:%S")}] {msg}'
        self.log.append(line)
        f = self._logf
        if f:
            try:
                f.write(line + '\n')
                f.flush()
            except Exception:
                pass

    def close_log(self):
        try:
            if self._logf:
                self._logf.close()
        except Exception:
            pass
        self._logf = None

    def step(self, name):
        self.steps.append({'name': name, 'status': 'running', 'pct': 0, 'note': '',
                           't0': time.time()})
        self.logf(f'▶ {name}')

    def step_eta(self):
        """当前步骤预计剩余秒数(进度≥3%才可估);不可估返回 None。"""
        s = self.cur()
        if not s or s['status'] != 'running' or s['pct'] < 3:
            return None
        return (100 - s['pct']) / s['pct'] * (time.time() - s['t0'])

    def overall_eta(self):
        """整体预计剩余秒数(整体进度≥8%才可估)。"""
        ov = self.overall()
        if ov < 8:
            return None
        e = (self.t_end or time.time()) - self.t0
        return (100 - ov) / ov * e

    def cur(self):
        for s in self.steps:
            if s['status'] == 'running':
                return s
        return self.steps[-1] if self.steps else None

    def set_pct(self, pct, note=''):
        s = self.cur()
        if s:
            s['pct'] = max(s['pct'], min(100, int(pct)))
            if note:
                s['note'] = note

    def finish_step(self, ok=True, note=''):
        s = self.cur()
        if s:
            s['status'] = 'done' if ok else 'failed'
            s['pct'] = 100 if ok else s['pct']
            if note:
                s['note'] = note

    def elapsed(self):
        return round((self.t_end or time.time()) - self.t0, 1)

    def overall(self):
        """整体进度 0-100:多文件队列 = (已完成文件数 + 当前文件内步骤均值) / 总数。"""
        inner = 0
        if self.steps:
            tot = sum(s['pct'] if s['status'] == 'running' else 100 for s in self.steps)
            inner = tot / len(self.steps)
        total = max(1, getattr(self, 'total', 1) or 1)
        done = getattr(self, 'idx', 0)
        frac = (done + inner / 100.0) / total
        if self.status == 'done':
            frac = 1.0
        return int(min(100, frac * 100))

    def kill_tree(self):
        self.cancelled = True
        for p in list(self.procs):
            if p.poll() is None:
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)


_FRAME_RE = re.compile(r'frame=\s*(\d+)')
_PROG_RE = re.compile(r'"progress"\s*:\s*(\d+)')
_FFMPEG_LOG_KEYS = ('tvai_', 'License', 'Model', 'Error', 'error', 'failed',
                    'Output #', 'Stream #', 'frame=', 'No such', 'Invalid')


def _consume(proc, job, est_total, tag, keyset='ffmpeg', pbase=0.0, pspan=100.0):
    for raw in proc.stdout:
        line = raw.rstrip()
        if not line:
            continue
        if keyset == 'ns':
            job.logf(f'[{tag}] {line}')
            m = _PROG_RE.search(line)
            if m:
                job.set_pct(pbase + int(m.group(1)) * pspan / 100.0)
        else:
            m = _FRAME_RE.search(line)
            if m and est_total > 0:
                job.set_pct(pbase + min(99, int(int(m.group(1)) * 100 / est_total)) * pspan / 100.0)
            if any(k in line for k in _FFMPEG_LOG_KEYS):
                job.logf(f'[{tag}] {line}')
    proc.wait()


def _proc_flags(job=None):
    """子进程创建标志:日常模式把 neuroserver/ffmpeg 降为 BelowNormal, CPU 侧(swscale/解码/编码)让路给浏览器。"""
    flags = CREATE_NO_WINDOW
    if job is not None and job.params.get('run_mode') == RUN_DAILY:
        flags |= BELOW_NORMAL_PRIORITY_CLASS
    return flags


def _popen(cmd, env, cwd=None, job=None):
    p = subprocess.Popen(cmd, env=env, cwd=cwd,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding='utf-8', errors='replace',
                         creationflags=_proc_flags(job))
    if job:
        job.procs.append(p)
        if job.cancelled:
            job.kill_tree()
    return p


# ---- 星光超分 (neuroserver) ------------------------------------------------

def run_upscale(job, in_path, out_path, p, pbase=0.0, pspan=100.0):
    if not (INSTALL and MODEL_STORE):
        raise RuntimeError('引擎不完整: 未找到 neuroserver 或模型库')
    model = p['model']
    info = job.info
    frames, w, h = info['frames'], info['width'], info['height']
    if model in ASTRA_MODELS and frames < 9:
        raise RuntimeError(f'Astra 系列模型需要至少 9 帧输入(当前 {frames} 帧)')

    scale = float(p['scale'])
    ow = int(round(w * scale)); ow += ow % 2
    oh = int(round(h * scale)); oh += oh % 2

    env = _env_common()
    ns_dir = INSTALL / 'neuroserver'
    env['PATH'] = str(INSTALL) + os.pathsep + str(ns_dir) + os.pathsep + env.get('PATH', '')
    env['TOPAZ_MODEL_STORE'] = str(MODEL_STORE)
    env.pop('TVAI_MODEL_DIR', None)     # 安装版授权走本机默认环境
    env.pop('TOPAZLABS_LICENSE', None)
    device_arg = []
    if p.get('gpu') not in (None, '', 'auto'):
        # PCI_BUS_ID + 只暴露所选卡,不受 CUDA FASTEST_FIRST 枚举顺序影响
        env['CUDA_DEVICE_ORDER'] = 'PCI_BUS_ID'
        env['CUDA_VISIBLE_DEVICES'] = str(int(p['gpu']))
        device_arg = ['--device', '0']

    if model == 'slp-26':
        filters = '[{"model": "%s", "enhancement_strength": %s, "softness": 1}]' % (model, p['strength'])
    else:
        filters = '[{"model": "%s", "enhancement_strength": %s}]' % (model, p['strength'])

    enc = NS_ENC_GPU if p.get('enc', 'gpu') == 'gpu' else NS_ENC_CPU
    cmd = [str(ns_dir / 'neuroserver.exe'), '--once',
           '--input-path', str(in_path),
           '--output-path', str(out_path),
           '--start-frame-idx', '0',
           '--end-frame-idx', str(frames),
           '--max-gpu-mem', str(p['vram']),
           '--filters', filters,
           '--output-width', str(ow),
           '--output-height', str(oh),
           '--upscale-factor', str(scale),
           '--ffmpeg-encoding', enc] + device_arg

    gpu_name = 'Auto' if p.get('gpu') in (None, '', 'auto') else f'驱动号{p["gpu"]}'
    job.logf(f'[超分] 模型 {model} | {w}x{h} → {ow}x{oh} (x{scale}) | '
             f'强度 {p["strength"]} | 显存上限 {p["vram"]}GiB | GPU {gpu_name}')
    rm = job.params.get('run_mode')
    if rm:
        job.logf(f'[运行] {rm} · 生效显存预算 {p["vram"]}GiB'
                 f'(模式预留 {RUN_RESERVE_GB.get(rm, 0):.1f}GiB)')

    tune = p.get('tune')
    if tune:
        applied = _apply_tune_env(env, tune)
        if applied:
            job.logf('[调优] ' + ', '.join(f'{k}={v}' for k, v in tune.items())
                     + ' (sitecustomize 注入)')

    fv = p.get('fast_vae') or {}
    if fv.get('enabled'):
        if model != 'slp-26':
            _clear_fast_vae_env(env)
            job.logf('[FastVAE] ⚠ Fast 3 VAE 混合仅支持星光 2.6 (slp-26),本次按原生运行')
        else:
            fv_ok, fv_detail = _apply_fast_vae_env(env, fv)
            if fv_ok:
                job.logf(f'[FastVAE] 启用 slp-26 采样 + slf-3 轻量 VAE 混合 ({fv_detail})')
                if not fast_vae_supported():
                    job.logf('[FastVAE] ⚠ 当前引擎未检测到 slf3 模块(需 20261208.0+),'
                             '实际运行会自动回退原生 VAE')
            else:
                _clear_fast_vae_env(env)
                job.logf(f'[FastVAE] ⚠ {fv_detail},回退原生 VAE')
    else:
        _clear_fast_vae_env(env)

    proc = _popen(cmd, env, cwd=str(ns_dir), job=job)
    _consume(proc, job, 0, '超分', keyset='ns', pbase=pbase, pspan=pspan)
    # 引擎偶发 0xC0000005 崩溃(实测崩在 torch 自带 libiomp5md.dll 的 OpenMP 工作线程),
    # 同一段重跑一次即可恢复;残留的半截输出先删掉
    if proc.returncode == 3221225477 and not job.cancelled:
        job.logf(f'[超分] ⚠ 引擎崩溃 (exit {proc.returncode} = 0xC0000005 访问冲突),'
                 '自动重跑本段一次 …')
        if os.path.isfile(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        proc = _popen(cmd, env, cwd=str(ns_dir), job=job)
        _consume(proc, job, 0, '超分', keyset='ns', pbase=pbase, pspan=pspan)
    if job.cancelled:
        raise RuntimeError('已取消')
    if proc.returncode != 0:
        raise RuntimeError(f'neuroserver 失败 (exit {proc.returncode}),详见日志')
    if not os.path.isfile(out_path):
        raise RuntimeError('neuroserver 未产生输出文件')
    return frames


# ---- 插帧 (tvai_fi) --------------------------------------------------------

def run_fi(job, in_path, out_path, p, frames_in=None, pbase=0.0, pspan=100.0):
    ff, _ = _ff()
    model = p['model']
    fps_in, fps_out = float(p['fps_in'] or 0), float(p['fps_out'] or 0)
    slowmo = float(p['slowmo'] or 1.0)
    if fps_in <= 0 or fps_out <= 0:
        raise RuntimeError(
            f'插帧帧率无效 (输入={fps_in}, 输出={fps_out}) —— 请检查「插帧参数」里的'
            '两个帧率输入框不能为空或 0')
    if fps_out < fps_in:
        raise RuntimeError(f'输出帧率({fps_out})不能小于输入帧率({fps_in})')
    if fps_out == fps_in and slowmo <= 1.0:
        raise RuntimeError('输出帧率需大于输入帧率,或把慢动作倍数设为 >1 做纯慢动作')
    if frames_in is None:
        frames_in = probe_video(in_path)['frames']

    env = _env_common()
    env['PATH'] = str(INSTALL) + os.pathsep + env.get('PATH', '')
    if MODEL_META:
        env['TVAI_MODEL_DIR'] = str(MODEL_META)

    rdt = float(p['rdt_sens']) * 0.2 / 100 if p.get('rdt_on') else 0.0
    device = -2 if p.get('gpu') in (None, '', 'auto') else int(p['gpu'])
    fi = (f'tvai_fi=model={model}:slowmo={slowmo}:rdt={rdt}:fps={int(fps_out)}:'
          f'device={device}:vram={p["vram"]}:instances={p["instances"]}')
    if p.get('scene'):
        fi += ':parameters=scene_change_threshold=1'
    job.logf(f'[插帧] 滤镜: {fi}')

    enc_args = (NS_ENC_GPU if p.get('enc', 'gpu') == 'gpu' else NS_ENC_CPU).split()
    cmd = [ff, '-y', '-stats_period', '5', '-loglevel', 'info', '-nostdin',
           '-hwaccel', 'cuvid',
           '-sws_flags', 'spline+accurate_rnd+full_chroma_int',
           '-i', str(in_path),
           '-filter_complex', f'[0:v]hwdownload,format=nv12,format=rgb48le,{fi}[vout]',
           '-map', '[vout]'] + enc_args + [str(out_path)]

    est = int(round(frames_in / fps_in * slowmo * fps_out)) if fps_in else 0
    est = max(est, 1)
    job.logf(f'[插帧] 模型 {model} | {fps_in:g} → {fps_out:g} fps (slowmo={slowmo}) | '
             f'实例 {p["instances"]} | vram {p["vram"]} | rdt={rdt} | '
             f'GPU {"Auto(-2)" if device == -2 else device} | 预计输出 ~{est} 帧')

    def _once():
        proc = _popen(cmd, env, job=job)
        _consume(proc, job, est, '插帧', pbase=pbase, pspan=pspan)
        return proc

    proc = _once()
    # Apollo tile 首次现场编译偶发 0xC0000005 段错误,缓存好后重跑即稳
    if proc.returncode == 3221225477 and not job.cancelled:
        job.logf('[插帧] 首次编译崩溃 (0xC0000005),自动重试一次 ...')
        job.set_pct(0)
        proc = _once()
    if job.cancelled:
        raise RuntimeError('已取消')
    if proc.returncode != 0:
        raise RuntimeError(f'ffmpeg 失败 (exit {proc.returncode}),详见日志')
    if not os.path.isfile(out_path):
        raise RuntimeError('ffmpeg 未产生输出文件')
    return est


# ---- 收尾:合并音轨 ---------------------------------------------------------

def mux_audio(job, video_only, src_with_audio, out_path, keep_audio=True):
    ff, _ = _ff()
    cmd = [ff, '-y', '-v', 'error', '-i', str(video_only)]
    if keep_audio:
        cmd += ['-i', str(src_with_audio), '-map', '0:v:0', '-map', '1:a:0?',
                '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k']
    else:
        cmd += ['-map', '0:v:0', '-c:v', 'copy']
    cmd += ['-movflags', '+faststart', str(out_path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600,
                       creationflags=CREATE_NO_WINDOW)
    if job.cancelled:
        raise RuntimeError('已取消')
    if r.returncode != 0 or not os.path.isfile(out_path):
        raise RuntimeError('合成失败: ' + (r.stderr or '')[-400:])
    job.logf('[合成] 已合并音轨 → ' + os.path.basename(str(out_path)).replace('.part.', '.'))


# ---- 试跑裁剪 ---------------------------------------------------------------

def _has_encoder(ff, enc):
    try:
        r = subprocess.run([ff, '-hide_banner', '-encoders'],
                           capture_output=True, text=True, timeout=20,
                           creationflags=CREATE_NO_WINDOW)
        return enc in (r.stdout + r.stderr)
    except Exception:
        return False


def trim_clip(job, in_path, out_path, n_frames):
    """试跑裁剪: Topaz ffmpeg 禁了 h264/hevc 软解,凡用它的方案必须 -hwaccel cuvid。
    依次回退: cuvid+nvenc → 系统 ffmpeg libx264(纯软解) → cuvid+h264_mf。"""
    ff, _ = _ff()
    base = ['-y', '-v', 'error', '-i', str(in_path), '-frames:v', str(n_frames)]
    plans = [(ff, ['-hwaccel', 'cuvid',
                   '-c:v', 'h264_nvenc', '-preset', 'p4', '-rc', 'constqp', '-qp', '18'])]
    sysff = shutil.which('ffmpeg')
    if sysff:
        sp = str(Path(sysff).resolve()).lower()
        if not (INSTALL and sp.startswith(str(INSTALL).lower())):
            plans.append((sysff, ['-c:v', 'libx264', '-crf', '16', '-preset', 'fast']))
    plans.append((ff, ['-hwaccel', 'cuvid', '-c:v', 'h264_mf',
                       '-rate_control', 'quality', '-quality', '65']))
    plans = [(f, a + ['-pix_fmt', 'yuv420p', '-c:a', 'copy']) for f, a in plans]

    r = None
    for f, enc in plans:
        r = subprocess.run([f] + base + enc + [str(out_path)],
                           capture_output=True, text=True, timeout=1800,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode == 0 and os.path.isfile(out_path):
            job.logf(f'[试跑] 已裁剪前 {n_frames} 帧 → 临时片段')
            return
    raise RuntimeError('试跑裁剪失败: ' + ((r.stderr or '')[-300:] if r else '无输出'))


# ---- 长视频分段 -------------------------------------------------------------

def gpu_vram_gb(gpu_sel='auto'):
    """所选卡的显存 GiB;查询失败按 16 兜底。"""
    idx = None
    if gpu_sel not in (None, '', 'auto'):
        try:
            idx = int(gpu_sel)
        except (TypeError, ValueError):
            idx = None
    for g in GPUS:
        if idx is not None and g['driver_idx'] == idx:
            return max(4.0, g['vram_mb'] / 1024.0)
    if GPUS:
        return max(4.0, GPUS[0]['vram_mb'] / 1024.0)
    return 16.0


def auto_seg_seconds(vram_setting, gpu_sel, ow, oh):
    """按显存智能分段:显存越大、输出越小 → 单段越长。
    显存上限≥90 视为"不设限",用显卡实际显存。
    公式: 秒 = clamp(显存GiB × 6 × (1080p面积/输出面积), 20, 300),5秒取整。"""
    vram = float(vram_setting) if vram_setting and float(vram_setting) < 90 \
        else gpu_vram_gb(gpu_sel)
    factor = min(2.0, max(0.25, (1920 * 1088) / max(1, int(ow) * int(oh))))
    sec = vram * 6 * factor
    return int(min(300, max(20, round(sec / 5) * 5)))


def split_video(job, in_path, out_dir, tag, seg_sec, info):
    """按时长均分并重编码分割(-ss 精确到帧, 保证各段无缝拼接)。
    优先 nvenc, 回退系统 ffmpeg libx264 → h264_mf。返回 [段文件路径]。"""
    ff, _ = _ff()
    dur = float(info.get('duration') or 0)
    if dur <= 0:
        fps = info.get('fps') or 24
        dur = (info.get('frames') or 0) / fps
    if dur <= 0:
        raise RuntimeError('无法得知视频时长,不能分段')
    n = max(1, int(-(-dur // seg_sec)))          # ceil
    actual = dur / n
    base = ['-y', '-v', 'error']
    plans = [(ff, ['-c:v', 'h264_nvenc', '-preset', 'p4', '-rc', 'constqp', '-qp', '18'])]
    sysff = shutil.which('ffmpeg')
    if sysff:
        sp = str(Path(sysff).resolve()).lower()
        if not (INSTALL and sp.startswith(str(INSTALL).lower())):
            plans.append((sysff, ['-c:v', 'libx264', '-crf', '16', '-preset', 'fast']))
    plans.append((ff, ['-c:v', 'h264_mf', '-rate_control', 'quality', '-quality', '65']))
    plans = [(f, a + ['-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k'])
             for f, a in plans]

    files = []
    reused = 0
    for i in range(n):
        out = out_dir / f'_seg{i:03d}_{tag}.mp4'
        if out.is_file() and out.stat().st_size > 0:      # 上次已切好 → 续跑复用
            files.append(out)
            reused += 1
            job.set_pct(min(99, int((i + 1) * 100 / n)), note=f'{i + 1}/{n} 段')
            continue
        part = _part_path(out)
        ss, t = i * actual, min(actual, dur - i * actual)
        ok = False
        r = None
        for f, a in plans:
            _drop(part)
            cmd = [f] + base + ['-ss', f'{ss:.3f}', '-t', f'{t:.3f}', '-i', str(in_path)] \
                + a + [str(part)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600,
                               creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0 and os.path.isfile(part) and os.path.getsize(part) > 0:
                ok = True
                break
        if not ok:
            _drop(part)
            raise RuntimeError(f'分割第 {i + 1}/{n} 段失败: '
                               + ((r.stderr if r else '') or '')[-300:])
        os.replace(part, out)                             # 完整写完才改成正式名
        files.append(out)
        job.set_pct(min(99, int((i + 1) * 100 / n)), note=f'{i + 1}/{n} 段')
    job.logf(f'[分割] {dur:.1f}s → {n} 段 × {actual:.1f}s'
             + (f'(复用上次已完成 {reused} 段)' if reused else ''))
    return files, n


def concat_segments(job, files, out_path):
    """同参数段无损拼接(concat demuxer, -c copy)。"""
    ff, _ = _ff()
    list_file = Path(out_path).with_suffix('.txt')
    list_file.write_text(''.join(f"file '{f}'\n" for f in files), encoding='utf-8')
    try:
        r = subprocess.run(
            [ff, '-y', '-v', 'error', '-f', 'concat', '-safe', '0',
             '-i', str(list_file), '-c', 'copy', str(out_path)],
            capture_output=True, text=True, timeout=3600,
            creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0 or not os.path.isfile(out_path):
            raise RuntimeError('拼接失败: ' + (r.stderr or '')[-400:])
    finally:
        try:
            list_file.unlink()
        except OSError:
            pass
    job.logf(f'[合并] {len(files)} 段 → ' + os.path.basename(out_path))


# ---- 任务编排 ---------------------------------------------------------------

def unique_path(directory, stem):
    """目标名已存在时追加 _2、_3……绝不覆盖。"""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f'{stem}.mp4'
    n = 2
    while p.exists():
        p = d / f'{stem}_{n}.mp4'
        n += 1
    return p


def _part_path(p):
    """原子落盘临时名: foo.mp4 → foo.part.mp4(同目录, 扩展名仍是 .mp4 以便引擎/ffmpeg 识别)。
    正式名存在 ⇔ 该步已完整跑完;中断后重跑同一任务时按正式名复用已完成片段。"""
    p = Path(p)
    return p.with_name(p.stem + '.part' + p.suffix)


def _drop(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


def _task_tag(src, p, seg_sec, info):
    """断点续跑标识:同一输入文件 + 同一套参数 → 同一个 tag(临时文件名带 tag)。
    换文件/改影响本步的参数 → tag 变,不会误用上次的旧片段。"""
    up, fi = p.get('upscale', {}), p.get('fi', {})
    mode = p.get('mode', 'upscale')
    st = Path(src).stat()
    key = {
        'src': str(Path(src)).lower(), 'size': st.st_size, 'mtime': st.st_mtime_ns,
        'mode': mode, 'trim': int(p.get('trim_frames') or 0),
        'seg': round(float(seg_sec or 0), 3),
    }
    if mode in ('upscale', 'chain'):
        fv = up.get('fast_vae') or {}
        fv_on = bool(fv.get('enabled'))
        key['up'] = [up.get('model'), float(up.get('scale') or 0),
                     float(up.get('strength') or 0), float(up.get('vram') or 0),
                     up.get('tune'), fv_on,
                     (fv.get('mode') if fv_on else None),
                     (bool(fv.get('desoft_on')) if fv_on else False),
                     (float(fv.get('desoft') or 0) if fv_on and fv.get('desoft_on') else 0.0),
                     (float(fv.get('sigma') or 0) if fv_on and fv.get('desoft_on') else 0.0),
                     (float(fv.get('thresh') or 0) if fv_on and fv.get('desoft_on') else 0.0),
                     (bool(fv.get('no_offload')) if fv_on else False)]
    if mode in ('fi', 'chain'):
        key['fi'] = [fi.get('model'), float(fi.get('fps_in') or info.get('fps') or 0),
                     float(fi.get('fps_out') or 0), float(fi.get('slowmo') or 1),
                     int(fi.get('instances') or 0), float(fi.get('vram') or 0),
                     bool(fi.get('rdt_on')), float(fi.get('rdt_sens') or 0),
                     bool(fi.get('scene'))]
    return hashlib.sha1(json.dumps(key, sort_keys=True, ensure_ascii=False,
                                   default=str).encode()).hexdigest()[:8]


def _task_tag_fi(tag, fi):
    key = [tag, fi.get('model'), fi.get('fps_in'), fi.get('fps_out'),
           fi.get('slowmo'), fi.get('instances'), fi.get('vram'),
           fi.get('rdt_on'), fi.get('rdt_sens'), fi.get('scene')]
    return hashlib.sha1(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:8]


def _cleanup_temps(out_dir, stems):
    """成功收尾时删掉本任务的全部临时产物(传入带通配的名字片段)。中断时不会走到这里——
    已完成的片段保留供下次续跑。"""
    for s in stems:
        for f in Path(out_dir).glob(s):
            _drop(f)


def _fmt_dur(sec):
    if sec >= 5400:
        return f'~{sec / 3600:.1f}小时'
    if sec >= 90:
        return f'~{sec / 60:.0f}分钟'
    return f'~{sec:.0f}秒'


def _save_perf(key, val):
    if val <= 0:
        return
    try:
        cfg = _load_config()
        cfg.setdefault('perf', {})[key] = {
            'k': round(val, 6),
            'date': datetime.now().strftime('%m-%d %H:%M'),
            'gpu': GPUS[0]['name'] if GPUS else ''}
        _save_config(cfg)
    except Exception:
        pass


def job_worker(job):
    """多文件队列:逐个文件跑完整管线;单文件失败记日志并继续下一个。"""
    def 处理单个(src_str):
        """处理一个文件。返回 'done' / 'failed' / 'cancelled'。"""
        p = dict(job.params)
        up, fi, out_cfg = dict(p.get('upscale', {})), p.get('fi', {}), p.get('out', {})
        mode = p.get('mode', 'upscale')

        src = Path(src_str).resolve()          # CLI 可能传相对路径,引擎子进程 cwd 不同,必须绝对
        out_dir = Path(out_cfg.get('dir') or src.parent)
        if out_cfg.get('dir'):
            out_dir = out_dir.resolve()
        prefix = (out_cfg.get('prefix') or '').strip()
        if out_cfg.get('date_sub'):
            out_dir = out_dir / datetime.now().strftime('%Y-%m-%d')

        # 试跑裁剪(文件名按输入+帧数确定,中断后可复用)
        work_in = src
        trim_n = int(p.get('trim_frames') or 0)
        tag_trim = None
        if trim_n > 0:
            st0 = src.stat()
            tag_trim = hashlib.sha1(json.dumps(
                [str(src).lower(), st0.st_size, st0.st_mtime_ns, trim_n]).encode()
            ).hexdigest()[:8]
            job.step(f'试跑裁剪 (前 {trim_n} 帧)')
            t = out_dir / f'_trim_{tag_trim}.mp4'
            if t.is_file() and t.stat().st_size > 0:
                job.logf('[试跑] 复用上次已裁剪的片段')
            else:
                part = _part_path(t)
                _drop(part)
                try:
                    trim_clip(job, src, part, trim_n)
                except Exception:
                    _drop(part)
                    raise
                os.replace(part, t)
            job.finish_step()
            work_in = t
        job.info = probe_video(work_in, log=job.logf)
        info = job.info
        job.logf(f'[输入] {info["width"]}x{info["height"]} · {info["fps"]:g}fps · '
                 f'{info["frames"]} 帧 · {info["duration"]}s')

        # 目标分辨率按当前输入的实际横竖屏逐文件解析:
        # 同一队列里横屏/竖屏混排也能各自对齐 16:9 平台画幅(不溢出、不拉伸)
        if mode in ('upscale', 'chain') and up.get('resolution'):
            rkey = str(up['resolution']).lower()
            s_res, ow_r, oh_r, fw_r, fh_r, r_note = resolution_scale(
                rkey, info['width'], info['height'])
            up = dict(up)
            up['scale'] = s_res
            p['upscale'] = up
            orient = '竖屏' if info['height'] > info['width'] else '横屏'
            job.logf(f'[分辨率] 目标 {RESOLUTION_LABELS.get(rkey, rkey)} {orient} '
                     f'画幅 {fw_r}x{fh_r} → 输出 {ow_r}x{oh_r} ({s_res:g}x)'
                     + (f' · {r_note}' if r_note else ''))

        # CLI 的 --tune auto/conservative 按当前文件真实输出面积重算;
        # 队列里横竖屏/画幅混排时不会沿用首个文件过激的时间块档位
        if mode in ('upscale', 'chain') and p.get('_tune_cli'):
            sc_t = float(up.get('scale') or 2.0)
            ow_t = int(round(info['width'] * sc_t / 2)) * 2
            oh_t = int(round(info['height'] * sc_t / 2)) * 2
            preset_t = {'auto': TUNE_PRESETS[0], 'native': TUNE_PRESETS[1],
                        'conservative': TUNE_PRESETS[2]}.get(p.get('_tune_cli'))
            up = dict(up)
            up['tune'] = tune_settings(
                preset_t, None, up.get('gpu', 'auto'),
                float(up.get('vram') or 96), ow_t * oh_t / 1e6)
            p['upscale'] = up

        # 输出命名: 源文件名_处理标注.mp4(在原名后追加,不整体重命名)
        # 标注默认按模式自动生成;用户在「文件名标注」里填了自定义文字则用它
        if prefix and prefix != 'Topaz':
            标注 = prefix
        else:
            标注 = []
            if mode in ('upscale', 'chain'):
                if up.get('resolution'):
                    rkey = str(up['resolution']).lower()
                    标注.append(f'星光{RESOLUTION_LABELS.get(rkey, rkey)}')
                else:
                    标注.append(f'星光{float(up.get("scale") or 2.0):g}x')
            if mode in ('fi', 'chain'):
                标注.append(f'插帧{float(fi.get("fps_out") or 60):g}fps')
            标注 = '_'.join(标注) or '处理'
        final = unique_path(out_dir, f'{src.stem}_{标注}')
        out_dir.mkdir(parents=True, exist_ok=True)

        # 分段规划:仅作用于星光超分;插帧永远整片单趟(流式处理+避免接缝丢帧)
        seg_sec = float(p.get('seg_seconds') or 0)
        if mode == 'fi':
            seg_sec = 0
        if seg_sec == 0 and mode in ('upscale', 'chain'):
            scale = float(up.get('scale') or 2.0)
            ow = int(round(info['width'] * scale)); ow += ow % 2
            oh = int(round(info['height'] * scale)); oh += oh % 2
            seg_sec = auto_seg_seconds(up.get('vram'), up.get('gpu'), ow, oh)
            vb = float(up.get('vram') or 96)
            vb = vb if vb < 90 else gpu_vram_gb(up.get('gpu'))
            job.logf(f'[分段] 自动: 可用显存 {vb:.1f}GiB, '
                     f'输出 {ow}x{oh} → 每段 ≈{seg_sec}s')
        dur = float(info.get('duration') or 0)
        if dur <= 0 and info.get('fps'):
            dur = info['frames'] / info['fps']
        n_seg = max(1, int(-(-dur // seg_sec))) if (seg_sec > 0 and dur > 0) else 1
        # 断点续跑标识:同一输入+同一套参数 → 同一 tag,临时文件名带它,重跑时认领上次完成的片段
        tag = _task_tag(src, p, seg_sec, info)

        # 跑前预估:按历史实测速度(秒/帧·百万像素)估算各阶段耗时
        perf = _load_config().get('perf') or {}
        est_parts = []
        fi_in_mpx = info['width'] * info['height'] / 1e6
        if mode in ('upscale', 'chain'):
            sc = float(up.get('scale') or 2.0)
            ow_ = int(round(info['width'] * sc)); ow_ += ow_ % 2
            oh_ = int(round(info['height'] * sc)); oh_ += oh_ % 2
            fi_in_mpx = ow_ * oh_ / 1e6          # 链式时插帧的输入=超分输出尺寸
            if perf.get('up_k'):
                est = info['frames'] * fi_in_mpx * perf['up_k']['k']
                est_parts.append(f'超分 {_fmt_dur(est)}')
        if mode in ('fi', 'chain') and perf.get('fi_k'):
            fi_ = fi or {}
            fps_in_ = float(fi_.get('fps_in') or info['fps'] or 24)
            fps_out_ = float(fi_.get('fps_out') or 60)
            slow_ = float(fi_.get('slowmo') or 1.0)
            out_fr = info['frames'] / fps_in_ * slow_ * fps_out_
            est = out_fr * fi_in_mpx * perf['fi_k']['k']
            est_parts.append(f'插帧 {_fmt_dur(est)}')
        if est_parts:
            job.logf('[预估] ' + ' + '.join(est_parts)
                     + '(按历史实测速度;分段会因重复加载模型略增)')

        # 物理分割(正式名文件存在 ⇒ 该段已完整切好;中断后重跑自动复用)
        if n_seg > 1:
            job.step(f'分割 ({n_seg} 段 × ~{seg_sec:.0f}s)')
            seg_files, n_seg = split_video(job, work_in, out_dir, tag, seg_sec, info)
            job.finish_step(note=f'{n_seg} 段')
        else:
            seg_files = [work_in]

        # 逐段星光超分
        frames_src = info['frames']
        if mode in ('upscale', 'chain'):
            t_up0 = time.time()
            job.step(f'星光超分 ({up.get("model", "slp-26")})' +
                     (f' · {n_seg}段' if n_seg > 1 else ''))
            outs = []
            span = 100.0 / n_seg
            for i, seg in enumerate(seg_files):
                t = out_dir / f'_ns{i:03d}_{tag}.mp4'
                if t.is_file() and t.stat().st_size > 0:      # 中断前已跑完 → 跳过
                    outs.append(t)
                    job.set_pct((i + 1) * span)
                    job.logf(f'[超分] 段 {i + 1}/{n_seg} 已完成(续跑复用,跳过)')
                    continue
                part = _part_path(t)
                _drop(part)                                    # 上次中断残留的半成品
                job.info = probe_video(seg)   # 每段帧数不同,run_upscale 依赖 job.info
                try:
                    run_upscale(job, seg, part, up, pbase=i * span, pspan=span)
                except Exception:
                    _drop(part)                                # 只丢本段半成品,已完成段保留
                    raise
                os.replace(part, t)                            # 完整跑完才改成正式名
                outs.append(t)
                job.logf(f'[超分] 段 {i + 1}/{n_seg} 完成 '
                         f'({job.info["frames"]} 帧 → {job.info["width"]}x{job.info["height"]})')
            job.finish_step()
            # 记录实测速度(秒/输入帧·输出百万像素),供下次跑前预估
            sc_ = float(up.get('scale') or 2.0)
            ow2 = int(round(info['width'] * sc_)); ow2 += ow2 % 2
            oh2 = int(round(info['height'] * sc_)); oh2 += oh2 % 2
            _save_perf('up_k', (time.time() - t_up0)
                       / max(1, frames_src) / (ow2 * oh2 / 1e6))
            if up.get('tune'):
                # 首跑即验证:本次运行自带 [slp-tune] 日志,无需额外测试
                mod = ''
                ok = False
                for l in job.log:
                    if '[slp-tune] applied' in l:
                        ok = True
                        m = re.search(r'module=([^\)]+)', l)
                        mod = m.group(1) if m else ''
                if ok:
                    set_tune_cache(True, mod)
                    job.logf('[调优] 注入已生效(本次运行自动验证并记忆,引擎升级前不再重测)')
                else:
                    set_tune_cache(False)
                    job.logf('[调优] ⚠ 注入未生效,已按原生参数运行(可点「测试注入」排查)')
            if n_seg == 1:
                cur = probe_video(outs[0])
                job.logf(f'[超分] 完成: {cur["width"]}x{cur["height"]}, '
                         f'{cur["frames"]} 帧 @ {cur["fps"]:g}fps')
                work_in = outs[0]
            else:
                # 超分后立即无损合并——链式时插帧吃整片,消除接缝丢帧;
                # 纯超分模式合并即收尾前的整片
                job.step('合并分段 (超分后无损拼接)')
                merged = out_dir / f'_merged_{tag}.mp4'
                if merged.is_file() and merged.stat().st_size > 0:
                    job.logf('[合并] 复用上次已合并的分段(续跑)')
                else:
                    part = _part_path(merged)
                    _drop(part)
                    try:
                        concat_segments(job, outs, part)
                    except Exception:
                        _drop(part)
                        raise
                    os.replace(part, merged)
                job.finish_step()
                work_in = merged
        else:
            work_in = seg_files[0]

        # 插帧:整片单趟(不做分段——流式处理显存恒定,分段反而丢接缝帧)
        if mode in ('fi', 'chain'):
            fi = dict(fi)
            if mode == 'chain' and not fi.get('fps_in'):
                fi['fps_in'] = info['fps']
            tag_fi = _task_tag_fi(tag, fi)
            t_fi0 = time.time()
            job.step(f'插帧 ({fi.get("model", "aion-1")}) · 整片')
            t = out_dir / f'_fi_{tag_fi}.mp4'
            if t.is_file() and t.stat().st_size > 0:
                job.logf('[插帧] 复用上次已完成的插帧文件(续跑)')
            else:
                part = _part_path(t)
                _drop(part)
                try:
                    run_fi(job, work_in, part, fi, frames_in=frames_src)
                except Exception:
                    _drop(part)
                    raise
                os.replace(part, t)
            job.finish_step()
            # 记录实测速度(秒/输出帧·输入百万像素)
            fps_in_ = float(fi.get('fps_in') or info['fps'] or 24)
            fps_out_ = float(fi.get('fps_out') or 60)
            slow_ = float(fi.get('slowmo') or 1.0)
            out_fr_total = frames_src / fps_in_ * slow_ * fps_out_
            _save_perf('fi_k', (time.time() - t_fi0)
                       / max(1.0, out_fr_total) / max(0.01, fi_in_mpx))
            work_in = t

        # 合成输出 (音轨+faststart):先写 .part,成功后再改成最终名
        job.step('合成输出 (音轨+faststart)')
        part = _part_path(final)
        _drop(part)
        try:
            mux_audio(job, work_in, src, part, keep_audio=out_cfg.get('keep_audio', True))
        except Exception:
            _drop(part)
            raise
        os.replace(part, final)
        job.finish_step()

        # 全部成功:清理本任务的全部临时产物(失败/取消/退出不会走到这里,已完成片段会保留供续跑)
        temps = [f'_seg*_{tag}*', f'_ns*_{tag}*', f'_merged_{tag}*']
        if mode in ('fi', 'chain'):
            temps.append(f'_fi_{tag_fi}*')
        if tag_trim:
            temps.append(f'_trim_{tag_trim}*')
        _cleanup_temps(out_dir, temps)

        return str(final)

    try:
        p = job.params
        job.total = max(1, len(job.pending))
        if job.total > 1:
            job.logf(f'=== 队列共 {job.total} 个视频,逐个处理 ===')
        失败清单 = []
        while True:
            if job.cancelled:
                break
            with job.pending_lock:
                if not job.pending:
                    break
                one = job.pending.pop(0)
            job.idx += 1
            job.total = job.idx + 1 + len(job.pending)   # 动态总数(运行中可追加)
            job.current_file = one
            job.steps = []               # 队列进度条按文件整体计,单文件步骤每轮重置
            job.logf(f'▶ [{job.idx}/{job.total}] {Path(one).name}')
            try:
                final = 处理单个(one)
                job.output = final
                job.queue_done.append((one, 'done', str(final)))
                job.logf(f'✔ 完成: {final}')
            except RuntimeError as e:
                if job.cancelled:
                    job.queue_done.append((one, 'cancelled', ''))
                    break
                失败清单.append(f'{Path(one).name}: {e}')
                job.queue_done.append((one, 'failed', str(e)[:300]))
                job.logf(f'✘ 失败: {e} —— 跳过,继续下一个')
            except Exception as e:
                原因 = f'{type(e).__name__}: {e}'
                失败清单.append(f'{Path(one).name}: {原因}')
                job.queue_done.append((one, 'failed', 原因[:300]))
                job.logf(f'✘ 异常: {原因} —— 跳过,继续下一个')
        if job.cancelled:
            job.status = 'cancelled'
            job.logf('■ 队列已取消')
        elif 失败清单:
            job.status = 'done'
            job.error = '; '.join(失败清单)[:800]
            成功 = sum(1 for _, s, *_ in job.queue_done if s == 'done')
            job.logf(f'✔ 队列结束: 成功 {成功}/{len(job.queue_done)},'
                     f'失败 {len(失败清单)}(明细见上)')
        else:
            job.status = 'done'
            job.logf(f'✔ 队列全部完成: {len(job.queue_done)}/{len(job.queue_done)}')
    except Exception as e:
        job.status = 'error'
        job.error = f'{type(e).__name__}: {e}'
        job.logf(f'✘ 异常: {job.error}')
    finally:
        job.t_end = time.time()
        # 不再统一清理临时文件:已完整跑完的片段/中间文件保留,供下次跑同一任务续跑复用
        # (成功收尾时在 处理单个 末尾清理;失败/取消/退出时只丢弃未写完的 .part 文件)
        job.close_log()
        with Job._lock:
            if Job.active is job:
                Job.active = None


def start_job(params):
    with Job._lock:
        if Job.active is not None and Job.active.status == 'running':
            return None, '已有任务在运行'
        job = Job(params)
        Job.active = job
    threading.Thread(target=job_worker, args=(job,), daemon=True).start()
    return job, None


def build_second_params(job):
    """第一遍结束后按 job.params['second'] 生成第二遍超分参数。
    返回 (params2|None, 成功输出列表, 提示/错误文本)。"""
    sec = (job.params or {}).get('second') or {}
    if not sec.get('enabled'):
        return None, [], ''
    key = sec.get('model_key') or SECOND_DEFAULT_KEY
    entry = SECOND_BY_KEY.get(key)
    if not entry:
        return None, [], '二次放大模型无效'
    label, model, scale = entry
    outs = []
    for item in job.queue_done:
        if len(item) < 3 or item[1] != 'done':
            continue
        pth = item[2]
        if pth and os.path.isfile(pth):
            pth = os.path.normpath(pth)
            if pth not in outs:
                outs.append(pth)
    if not outs:
        return None, [], '[二次] 第一遍没有成功输出,跳过二次放大'
    params2 = copy.deepcopy(job.params)
    params2['mode'] = 'upscale'                 # 第二遍只超分,不再重复插帧
    params2['input'] = outs[0]
    params2['inputs'] = outs
    params2['trim_frames'] = 0                  # 第一遍输出都是完整时长
    params2['second'] = dict(sec, enabled=False) # 防止递归再次触发
    params2['_second_pass'] = True
    up2 = dict(params2.get('upscale') or {})
    up2['model'] = model
    up2['scale'] = float(scale)
    up2['resolution'] = None                    # 清掉平台目标,按第二遍指定倍数走
    if model != 'slp-26':
        # Fast 3 VAE 仅支持 slp-26;第二遍换其他模型时关闭,避免校验失败/误注入
        fv2 = dict(up2.get('fast_vae') or {})
        fv2['enabled'] = False
        fv2['no_offload'] = False
        up2['fast_vae'] = fv2
    params2['upscale'] = up2
    out2 = dict(params2.get('out') or {})
    # 第二遍输入是第一遍成品:清空输出目录/日期子目录,成品直接落在第一遍成品旁边
    out2['dir'] = ''
    out2['date_sub'] = False
    out2['prefix'] = ''    # 第一遍成品名已带原标注,第二遍用自动标注避免重复自定义前缀
    params2['out'] = out2
    return params2, outs, label


def _validate(params):
    mode = params.get('mode')
    if mode not in ('upscale', 'fi', 'chain'):
        return '无效的模式'
    inputs = list(params.get('inputs') or [])
    if not inputs and params.get('input'):
        inputs = [params['input']]
    if not inputs:
        return '请先添加视频文件'
    缺 = [os.path.basename(x) for x in inputs if not os.path.isfile(x)]
    if 缺:
        return '以下视频文件不存在: ' + '、'.join(缺[:5]) + ('…' if len(缺) > 5 else '')
    up, fi = params.get('upscale', {}), params.get('fi', {})
    if mode in ('upscale', 'chain'):
        if up.get('model') not in [m for _, m in SLP_MODELS]:
            return '无效的超分模型'
        if up.get('resolution'):
            if str(up['resolution']).lower() not in RESOLUTION_TARGETS:
                return '无效的目标分辨率(支持 1080p / 2k / 4k)'
        else:
            s = float(up.get('scale') or 0)
            if not (1.0 <= s <= 4.0):
                return '放大倍数需在 1.0 ~ 4.0'
    if mode in ('fi', 'chain'):
        if fi.get('model') not in [m for _, m in FI_MODELS]:
            return '无效的插帧模型'
        fps_in, fps_out = float(fi.get('fps_in') or 0), float(fi.get('fps_out') or 0)
        # chain 模式 fps_in=0 合法(worker 自动按源帧率填充);纯插帧必须显式给出
        if mode == 'fi' and fps_in <= 0:
            return '插帧需要输入帧率'
        if fps_out <= 0:
            return '插帧需要输出帧率'
        if fps_out < fps_in:
            return '输出帧率不能小于输入帧率'
        if fps_out == fps_in and float(fi.get('slowmo') or 1) <= 1.0:
            return '输出帧率需大于输入帧率,或慢动作倍数 >1'
    sec = params.get('second') or {}
    if sec.get('enabled'):
        if mode not in ('upscale', 'chain'):
            return '二次放大仅支持超分或超分+插帧模式'
        if sec.get('model_key') not in SECOND_BY_KEY:
            return '二次放大模型无效'
    out = params.get('out', {})
    if out.get('dir') and not os.path.isdir(out['dir']):
        try:
            os.makedirs(out['dir'], exist_ok=True)
        except Exception:
            return '输出目录无法创建'
    seg = int(float(params.get('seg_seconds') or 0))
    if seg and not (10 <= seg <= 3600):
        return '分段秒数需为 0(按显存自动)或 10 ~ 3600'
    tune = params.get('upscale', {}).get('tune')
    if tune:
        if not (SLPTUNE_DIR / 'sitecustomize.py').is_file():
            return '缺少 slptune 注入组件(与主程序同目录)'
        chunk = tune.get('PIX_CHUNK')
        if chunk is not None and not (chunk >= 5 and (chunk - 1) % 4 == 0 and chunk <= SLP_TUNE_CHUNK_MAX):
            return f'时间块须为 4n+1(如 33/49/121)且 ≤{SLP_TUNE_CHUNK_MAX}'
        for k in ('ENC_TILE', 'DEC_TILE'):
            if tune.get(k) and tune[k] < 128:
                return 'VAE tile 不得小于 128'
        if tune.get('ENC_OVERLAP', 0) >= tune.get('ENC_TILE', 1 << 30) or \
           tune.get('DEC_OVERLAP', 0) >= tune.get('DEC_TILE', 1 << 30):
            return 'tile 重叠须小于 tile 本身'
    fv = up.get('fast_vae') or {}
    if fv.get('enabled'):
        if up.get('model') != 'slp-26':
            return 'Fast 3 VAE 混合仅支持星光 2.6 (slp-26)'
        if not (SLPTUNE_DIR / 'sitecustomize.py').is_file() \
                or not (SLPTUNE_DIR / 'slpfastvae.py').is_file():
            return '缺少 slptune/slpfastvae.py 注入组件'
        if fv.get('mode') not in ('both', 'encoder', 'decoder'):
            return '无效的 Fast VAE 模式'
        if fv.get('desoft_on'):
            try:
                amt = float(fv.get('desoft', 0))
                sigma = float(fv.get('sigma', 1.2))
                thresh = float(fv.get('thresh', 0))
            except (TypeError, ValueError):
                return 'Fast VAE 柔化参数无效'
            if not (0.0 <= amt <= 1.0):
                return 'Fast VAE 柔化强度需在 0 ~ 1'
            if not (0.3 <= sigma <= 6.0):
                return 'Fast VAE 柔化 σ 需在 0.3 ~ 6.0'
            if thresh < 0:
                return 'Fast VAE 柔化阈值不能为负'
    return None


def _load_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save_config(cfg):
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                               encoding='utf-8')
    except Exception:
        pass


# ===========================================================================
# tkinter UI(Windows 原生 vista 主题风格:系统控件 + Segoe UI + 浅色窗口)
# ===========================================================================

BG = '#f0f0f0'; BG2 = '#ffffff'; LINE = '#d0d0d0'
TX = '#1b1b1b'; TX2 = '#6b6b6b'
GOLD = '#0067c0'      # Windows 强调色(蓝)
GOLD2 = '#005a9e'
OK = '#107c10'; ERR = '#c42b1c'; WARN = '#9c6b00'
LOG_BG = '#1e1e1e'; LOG_FG = '#d4d4d4'
FONT = 'Segoe UI'


class App:
    def __init__(self, root):
        self.root = root
        self.job = None            # 当前展示的任务
        self._shutdown_pending = False
        self.shown_log_n = 0
        self.info = None           # 最近一次探测结果
        self._probe_after = None
        root.title('Topaz 星光独立UI — 无需 ComfyUI')
        try:
            sw = root.winfo_fpixels('1i') / 96.0   # DPI 等比(150% 缩放 ≈ 1.5)
        except Exception:
            sw = 1.0
        root.minsize(int(700 * sw), int(600 * sw))

        self._style()
        self.vars = self._make_vars()
        self._build()
        self._load_last()
        self._poll()
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)

    # ---- 样式:Windows 原生 vista 主题(系统控件/焦点/悬停/DPI 渲染全走系统) ----
    def _style(self):
        s = ttk.Style(self.root)
        for theme in ('vista', 'winnative', 'clam'):
            try:
                s.theme_use(theme)
                break
            except tk.TclError:
                continue
        s.configure('.', font=(FONT, 9))
        s.configure('Dim.TLabel', foreground=TX2, font=(FONT, 8))
        s.configure('Head.TLabel', foreground=GOLD, font=(FONT, 9, 'bold'))
        s.configure('TLabelframe.Label', foreground='#2b2b2b',
                    font=(FONT, 9, 'bold'))
        s.configure('Run.TButton', font=(FONT, 11, 'bold'), padding=(16, 6))
        s.configure('Accent.TButton', font=(FONT, 9))

    # ---- 变量 ----
    def _make_vars(self):
        v = {}
        v['inpath'] = tk.StringVar()
        v['mode'] = tk.StringVar(value='upscale')
        v['u_model'] = tk.StringVar(value='星光 2.6 (推荐)')
        v['u_scale'] = tk.StringVar(value='2.0')
        v['u_strength'] = tk.DoubleVar(value=1.0)
        v['u_strength_v'] = tk.StringVar(value='1.0')
        v['u_vram'] = tk.StringVar(value='96')
        v['runmode'] = tk.StringVar(value=RUN_DAILY)
        v['u_fps'] = tk.StringVar(value='24')
        v['f_model'] = tk.StringVar(value='Aion 补帧 (AI视频推荐)')
        v['f_fps_in'] = tk.StringVar(value='24')
        v['f_fps_out'] = tk.StringVar(value='60')
        v['f_slowmo'] = tk.StringVar(value='1.0')
        v['f_inst'] = tk.StringVar(value='2')
        v['f_vram'] = tk.StringVar(value='0.85')
        v['f_rdt'] = tk.BooleanVar(value=True)
        v['f_sens'] = tk.StringVar(value='5')
        v['f_scene'] = tk.BooleanVar(value=False)
        v['gpu'] = tk.StringVar(value='auto')
        v['enc'] = tk.StringVar(value='GPU (h264_nvenc 快)')
        v['trim'] = tk.StringVar(value='0')
        v['o_dir'] = tk.StringVar()
        v['o_prefix'] = tk.StringVar(value='')
        v['o_date'] = tk.BooleanVar(value=True)
        v['o_audio'] = tk.BooleanVar(value=True)
        v['shutdown'] = tk.BooleanVar(value=False)
        v['seg'] = tk.StringVar(value='0')
        v['tune'] = tk.StringVar(value=TUNE_PRESETS[0])
        v['tune_chunk'] = tk.StringVar(value='33')
        v['tune_conv'] = tk.StringVar(value='4')
        v['tune_enc'] = tk.StringVar(value='512')
        v['tune_dec'] = tk.StringVar(value='384')
        v['fv_enable'] = tk.BooleanVar(value=False)
        v['fv_mode'] = tk.StringVar(value=FAST_VAE_MODES[0][0])
        v['fv_desoft_on'] = tk.BooleanVar(value=False)
        v['fv_desoft'] = tk.StringVar(value='0.35')
        v['fv_sigma'] = tk.StringVar(value='1.2')
        v['fv_thresh'] = tk.StringVar(value='0.0')
        v['fv_no_offload'] = tk.BooleanVar(value=False)
        v['second_on'] = tk.BooleanVar(value=False)
        v['second_model'] = tk.StringVar(value=SECOND_MODELS[0][0])
        v['outsize'] = tk.StringVar(value='')
        v['status'] = tk.StringVar(value='')
        return v

    # ---- 布局 ----
    def _row(self, parent, *children, pady=2, fill_x=True):
        f = ttk.Frame(parent)
        f.pack(fill='x', pady=pady)
        f.lower()   # 子控件先于 f 创建(作为实参),Tk 按创建序堆叠,必须把 f 压到子控件之下
        for c in children:
            if isinstance(c, tuple):
                w, opt = c
            else:
                w, opt = c, {}
            if w is not None:
                w.pack(in_=f, side='left', **opt)
        return f

    def _lab(self, parent, text, dim=False):
        return ttk.Label(parent, text=text, style='Dim.TLabel' if dim else 'TLabel',
                         width=9 if not dim else 0, anchor='e' if not dim else 'w')

    def _build(self):
        pad = {'padx': 10, 'pady': 6}
        main = ttk.Frame(self.root)
        main.pack(fill='both', expand=True, **pad)

        # ── 标题 + 引擎状态 ──
        head = self._row(main, pady=(0, 4),
                         fill_x=True)
        ttk.Label(head, text='Topaz 星光独立UI', font=(FONT, 13, 'bold'),
                  foreground=GOLD).pack(side='left')
        ttk.Label(head, text='  直接调用本机 Topaz Video 引擎 · 单文件 · 无浏览器',
                  style='Dim.TLabel').pack(side='left')
        self.eng_btn = ttk.Button(head, text='引擎设置…', width=11,
                                  command=self._engine_dialog)
        self.eng_btn.pack(side='right', padx=(8, 0))
        self.eng_lbl = ttk.Label(head, text='', font=(FONT, 8))
        self.eng_lbl.pack(side='right')
        self._refresh_engine_ui()

        # ── ① 输入 ──
        lf1 = ttk.Labelframe(main, text=' ① 输入视频 ')
        lf1.pack(fill='x', pady=4)
        in_e = ttk.Entry(lf1, textvariable=self.vars['inpath'], width=40)
        in_e.bind('<Return>', lambda *_: self._add_from_entry())
        self._row(lf1,
                  (in_e, {'fill': 'x', 'expand': True, 'padx': (0, 6)}),
                  (ttk.Button(lf1, text='添加到列表', width=10, command=self._add_from_entry), {}),
                  (ttk.Button(lf1, text='选择视频…', width=10, command=self._browse_multi), {}),
                  pady=4)
        # 列表是唯一输入来源:添加即入列表(带状态标记),未执行的可删/可排序
        self._rows: list[dict] = []      # [{'path': str, 'status': pending/running/done/failed/cancelled}]
        qwrap = ttk.Frame(lf1)
        qwrap.pack(fill='x', pady=(0, 4))
        self.queue_list = tk.Listbox(qwrap, height=4, bg=BG2, fg=TX,
                                     selectbackground='#cfe3f7',
                                     selectforeground=TX, relief='flat',
                                     highlightthickness=1,
                                     highlightbackground=LINE, activestyle='none')
        qs = ttk.Scrollbar(qwrap, command=self.queue_list.yview)
        self.queue_list.configure(yscrollcommand=qs.set)
        self.queue_list.pack(side='left', fill='both', expand=True)
        qs.pack(side='right', fill='y')
        self.queue_list.bind('<<ListboxSelect>>', self._on_queue_select)
        qbtn = ttk.Frame(lf1)
        qbtn.pack(fill='x', pady=(2, 0))
        for 文本, 命令 in (('移除', self._queue_remove), ('上移', lambda: self._queue_move(-1)),
                          ('下移', lambda: self._queue_move(1)),
                          ('清已完成', self._queue_clear_done),
                          ('清空', self._queue_clear)):
            ttk.Button(qbtn, text=文本, width=8, command=命令).pack(side='left', padx=(0, 4))
        ttk.Label(qbtn, text='按序逐个处理;运行中也能继续添加', style='Dim.TLabel').pack(side='left', padx=(6, 0))
        self.info_lbl = ttk.Label(lf1, text=self._IN_HINT, style='Dim.TLabel',
                                  wraplength=780, justify='left')
        self.info_lbl.pack(fill='x', pady=(0, 5))

        # ── ② 模式 ──
        lf2 = ttk.Labelframe(main, text=' ② 模式 ')
        lf2.pack(fill='x', pady=4)
        mrow = self._row(lf2, pady=4)
        for text, val in (('星光超分', 'upscale'), ('插帧', 'fi'), ('超分 + 插帧', 'chain')):
            ttk.Radiobutton(mrow, text=text, value=val, variable=self.vars['mode'],
                            command=self._on_mode, width=11).pack(side='left', padx=(0, 8))

        # -- 超分参数 --
        self.p_up = ttk.Labelframe(main, text=' 超分参数 ')
        self.p_up.pack(fill='x', pady=4)
        um = self._row(self.p_up,
                       (self._lab(self.p_up, '模型'), {'padx': (0, 6)}),
                       (ttk.Combobox(self.p_up, textvariable=self.vars['u_model'], width=24,
                                     state='readonly',
                                     values=[d for d, _ in SLP_MODELS]), {}),
                       (ttk.Label(self.p_up, text='放大倍数'), {'padx': (16, 6)}),
                       (ttk.Spinbox(self.p_up, textvariable=self.vars['u_scale'],
                                    from_=1.0, to=4.0, increment=0.01, width=7,
                                    command=self._upd_size), {}),
                       (ttk.Label(self.p_up, textvariable=self.vars['outsize'],
                                  foreground=GOLD), {'padx': (8, 0)}),
                       pady=4)
        # 模型选择提示:含 8G 及以下显存的推荐配置
        self.model_hint = ttk.Label(self.p_up, style='Dim.TLabel', wraplength=760,
                                    justify='left',
                                    text=("模型提示: 星光 2.6 画质最佳 · 星光 Mini 轻量快速,8G 显存友好"
                                          "(首次用前需先在 Topaz GUI 里选 Mini 跑一次以下载权重) · "
                                          "Astra 家族需 ≥9 帧 · 8G 及以下显存建议把「显存上限」填 8,"
                                          "并调优选「保守省显存」"))
        self.model_hint.pack(fill='x', pady=(0, 2))
        um.pack(fill='x')
        qrow = self._row(self.p_up, pady=1)
        ttk.Label(qrow, text='平台目标(横竖屏自动):', style='Dim.TLabel').pack(side='left')
        # 对标视频平台画幅:短边 1080/1440/2160,自动按源片横竖屏选 16:9 平台画幅
        # (横屏 1920×1080/2560×1440/3840×2160,竖屏 1080×1920/1440×2560/2160×3840);
        # contain 适配不超框、不拉伸,避免非 16:9 源片被顶出超大尺寸浪费像素
        for txt, tw in (('1080p', 1080), ('2K', 1440), ('4K', 2160)):
            ttk.Button(qrow, text='→' + txt, width=7,
                       command=lambda t=tw: self._set_target(t)).pack(side='left', padx=2)
        ttk.Label(qrow, text='  增强强度(0.7柔和/1.0默认/1.3最猛):', style='Dim.TLabel').pack(side='left', padx=(10, 2))
        sc = ttk.Scale(qrow, from_=0.5, to=1.5, variable=self.vars['u_strength'],
                       command=self._on_strength, length=130)
        sc.pack(side='left')
        ttk.Label(qrow, textvariable=self.vars['u_strength_v'], foreground=GOLD,
                  width=4).pack(side='left')
        self.runmode_cb = ttk.Combobox(self.p_up, textvariable=self.vars['runmode'],
                                       state='readonly', width=27, values=RUN_MODES)
        self.runmode_cb.bind('<<ComboboxSelected>>',
                             lambda *_: (self._upd_seg(), self._upd_tune()))
        self._row(self.p_up,
                  (self._lab(self.p_up, '运行模式'), {'padx': (0, 6)}),
                  (self.runmode_cb, {}),
                  (self._lab(self.p_up, '显存上限'), {'padx': (16, 6)}),
                  (ttk.Spinbox(self.p_up, textvariable=self.vars['u_vram'],
                               from_=4.0, to=96.0, increment=0.1, width=7), {}),
                  (ttk.Label(self.p_up, text='GiB'), {'padx': (4, 0)}),
                  pady=4)
        self.vram_hint = ttk.Label(self.p_up, text='', style='Dim.TLabel')
        self._row(self.p_up,
                  (self.vram_hint, {}),
                  (ttk.Label(self.p_up, text='   输出帧率'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.p_up, textvariable=self.vars['u_fps'],
                               from_=1, to=120, increment=1, width=6), {}),
                  (ttk.Label(self.p_up, text='与视频实际帧率一致', style='Dim.TLabel'),
                   {'padx': (6, 0)}),
                  pady=4)

        # -- Fast 3 VAE 混合(实验,挂超分参数下,切到插帧模式自动隐藏) --
        fv_lf = ttk.Labelframe(self.p_up, text=' Fast 3 VAE 混合 (实验 · 仅星光 2.6) ')
        fv_lf.pack(fill='x', pady=(4, 2))
        self._row(fv_lf,
                  (ttk.Checkbutton(fv_lf, text='启用 Fast 3 VAE (slp-26 采样 + slf-3 轻量 VAE)',
                                   variable=self.vars['fv_enable'], command=self._upd_fv), {}),
                  (ttk.Label(fv_lf, text='模式'), {'padx': (14, 4)}),
                  (ttk.Combobox(fv_lf, textvariable=self.vars['fv_mode'], state='readonly',
                                width=18, values=[d for d, _ in FAST_VAE_MODES]), {}),
                  (ttk.Checkbutton(fv_lf, text='禁止 VAE offload(大显存)',
                                   variable=self.vars['fv_no_offload']), {'padx': (14, 0)}),
                  pady=3)
        self._row(fv_lf,
                  (ttk.Checkbutton(fv_lf, text='解码柔化',
                                   variable=self.vars['fv_desoft_on'], command=self._upd_fv), {}),
                  (ttk.Label(fv_lf, text='强度 0~1'), {'padx': (8, 4)}),
                  (ttk.Spinbox(fv_lf, textvariable=self.vars['fv_desoft'],
                               from_=0.0, to=1.0, increment=0.05, width=6), {}),
                  (ttk.Label(fv_lf, text='σ'), {'padx': (12, 4)}),
                  (ttk.Spinbox(fv_lf, textvariable=self.vars['fv_sigma'],
                               from_=0.3, to=6.0, increment=0.1, width=6), {}),
                  (ttk.Label(fv_lf, text='微纹理阈值(0=关)'), {'padx': (12, 4)}),
                  (ttk.Spinbox(fv_lf, textvariable=self.vars['fv_thresh'],
                               from_=0.0, to=5.0, increment=0.1, width=6), {}),
                  pady=1)
        self.fv_hint = ttk.Label(fv_lf, text='', style='Dim.TLabel',
                                 wraplength=780, justify='left')
        self.fv_hint.pack(fill='x', pady=(0, 3))
        self._upd_fv()

        # -- 自动二次放大(第一遍全部完成后,把成功输出重新入队只做第二遍超分) --
        sec_lf = ttk.Labelframe(self.p_up, text=' 二次放大 (自动) ')
        sec_lf.pack(fill='x', pady=(4, 2))
        self.second_cb = ttk.Combobox(
            sec_lf, textvariable=self.vars['second_model'], state='readonly',
            width=20, values=[d for d, *_ in SECOND_MODELS])
        self._row(sec_lf,
                  (ttk.Checkbutton(sec_lf, text='第一遍完成后自动二次放大',
                                   variable=self.vars['second_on'],
                                   command=self._upd_second), {}),
                  (ttk.Label(sec_lf, text='第二遍模型'), {'padx': (14, 4)}),
                  (self.second_cb, {}),
                  pady=3)
        self.second_hint = ttk.Label(
            sec_lf, style='Dim.TLabel', wraplength=780, justify='left',
            text='第一遍队列全部结束后,只把成功输出重新入队再做一遍超分(不重复插帧);'
                 '第二遍选星光 2.6 时沿用上面的 Fast 3 VAE 设置,选其他模型自动关闭 Fast VAE')
        self.second_hint.pack(fill='x', pady=(0, 3))
        self._upd_second()

        # -- 插帧参数 --
        self.p_fi = ttk.Labelframe(main, text=' 插帧参数 ')
        frow = self._row(self.p_fi,
                         (self._lab(self.p_fi, '模型'), {'padx': (0, 6)}),
                         (ttk.Combobox(self.p_fi, textvariable=self.vars['f_model'], width=22,
                                       state='readonly',
                                       values=[d for d, _ in FI_MODELS]), {}),
                         (ttk.Label(self.p_fi, text='帧率'), {'padx': (16, 6)}),
                         (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_fps_in'],
                                      from_=1, to=240, increment=0.001, width=7), {}),
                         (ttk.Label(self.p_fi, text='→'), {'padx': 4}),
                         (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_fps_out'],
                                      from_=2, to=240, increment=1, width=7), {}),
                         pady=4)
        frow.pack(fill='x')
        self._row(self.p_fi,
                  (self._lab(self.p_fi, '慢动作'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_slowmo'],
                               from_=1.0, to=8.0, increment=0.1, width=7), {}),
                  (ttk.Label(self.p_fi, text='倍(2.0=时长翻倍)', style='Dim.TLabel'), {'padx': (6, 20)}),
                  (ttk.Label(self.p_fi, text='并行实例'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_inst'],
                               from_=0, to=3, increment=1, width=5), {}),
                  (ttk.Label(self.p_fi, text='(2 比 1 快约31%)', style='Dim.TLabel'), {'padx': (6, 20)}),
                  (ttk.Label(self.p_fi, text='显存占用'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_vram'],
                               from_=0.1, to=1.0, increment=0.05, width=5), {}),
                  pady=1)
        self._row(self.p_fi,
                  (ttk.Checkbutton(self.p_fi, text='重复帧检测',
                                   variable=self.vars['f_rdt']), {}),
                  (ttk.Label(self.p_fi, text='敏感性1-100'), {'padx': (8, 4)}),
                  (ttk.Spinbox(self.p_fi, textvariable=self.vars['f_sens'],
                               from_=1, to=100, increment=1, width=6), {}),
                  (ttk.Checkbutton(self.p_fi, text='场景检测(多镜头素材建议开)',
                                   variable=self.vars['f_scene']), {'padx': (16, 0)}),
                  pady=4)

        # -- 公共 --
        lf3 = ttk.Labelframe(main, text=' GPU / 编码 / 试跑 ')
        lf3.pack(fill='x', pady=4)
        self.gpu_cb = ttk.Combobox(lf3, textvariable=self.vars['gpu'], state='readonly', width=30)
        self._row(lf3,
                  (self._lab(lf3, 'GPU'), {'padx': (0, 6)}),
                  (self.gpu_cb, {}),
                  (ttk.Label(lf3, text='输出编码'), {'padx': (20, 6)}),
                  (ttk.Combobox(lf3, textvariable=self.vars['enc'], state='readonly', width=18,
                                values=['GPU (h264_nvenc 快)', 'CPU (h264_mf 兼容)']), {}),
                  (ttk.Label(lf3, text='试跑帧数(0=全部;先填10试通)'), {'padx': (20, 6)}),
                  (ttk.Spinbox(lf3, textvariable=self.vars['trim'],
                               from_=0, to=100000, increment=1, width=7), {}),
                  pady=4)
        self.gpu_cb['values'] = ['Auto (自动)'] + [f'GPU {i}: {n}' for i, n in
                                                   ((g['driver_idx'], g['name']) for g in GPUS)]
        self.gpu_cb.current(0)
        self.seg_spin = ttk.Spinbox(lf3, textvariable=self.vars['seg'],
                                    from_=0, to=3600, increment=10, width=7)
        self.seg_hint = ttk.Label(lf3, text='0=按显存自动', style='Dim.TLabel')
        self._row(lf3,
                  (self._lab(lf3, '分段秒数'), {'padx': (0, 6)}),
                  (self.seg_spin, {}),
                  (self.seg_hint, {'padx': (10, 0)}),
                  (ttk.Label(lf3, text='长视频自动切分→逐段处理→无损拼接,防显存溢出、进度更细',
                             style='Dim.TLabel'), {'padx': (12, 0)}),
                  pady=1)

        # ── 引擎调优(星光超分) ──
        lf6 = ttk.Labelframe(main, text=' 引擎调优 (星光超分) ')
        lf6.pack(fill='x', pady=4)
        self.tune_cb = ttk.Combobox(lf6, textvariable=self.vars['tune'], state='readonly',
                                    width=20, values=TUNE_PRESETS)
        self.tune_hint = ttk.Label(lf6, text='', style='Dim.TLabel')
        self.tune_test_btn = ttk.Button(lf6, text='测试注入', width=10,
                                        command=self._test_tune)
        self._row(lf6,
                  (self._lab(lf6, '预设'), {'padx': (0, 6)}),
                  (self.tune_cb, {}),
                  (self.tune_test_btn, {'padx': (10, 0)}),
                  (self.tune_hint, {'padx': (10, 0)}),
                  pady=4)
        self.tune_custom = ttk.Frame(lf6)
        self._row(self.tune_custom,
                  (self._lab(self.tune_custom, '时间块'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.tune_custom, textvariable=self.vars['tune_chunk'],
                               from_=5, to=SLP_TUNE_CHUNK_MAX, increment=4, width=6), {}),
                  (ttk.Label(self.tune_custom, text='帧(4n+1)'), {'padx': (2, 16)}),
                  (ttk.Label(self.tune_custom, text='VAE上限'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.tune_custom, textvariable=self.vars['tune_conv'],
                               from_=1, to=64, increment=1, width=5), {}),
                  (ttk.Label(self.tune_custom, text='GB'), {'padx': (2, 16)}),
                  (ttk.Label(self.tune_custom, text='编码tile'), {'padx': (0, 6)}),
                  (ttk.Spinbox(self.tune_custom, textvariable=self.vars['tune_enc'],
                               from_=128, to=2048, increment=32, width=6), {}),
                  (ttk.Label(self.tune_custom, text='解码tile'), {'padx': (16, 6)}),
                  (ttk.Spinbox(self.tune_custom, textvariable=self.vars['tune_dec'],
                               from_=128, to=2048, increment=32, width=6), {}),
                  pady=1)
        self.tune_cb.bind('<<ComboboxSelected>>', lambda *_: self._upd_tune())

        # ── ③ 输出 ──
        lf4 = ttk.Labelframe(main, text=' ③ 输出 ')
        lf4.pack(fill='x', pady=4)
        self._row(lf4,
                  (self._lab(lf4, '目录'), {'padx': (0, 6)}),
                  (ttk.Entry(lf4, textvariable=self.vars['o_dir'], width=40),
                   {'fill': 'x', 'expand': True, 'padx': (0, 6)}),
                  (ttk.Button(lf4, text='…', width=4, command=self._browse_dir), {}),
                  (ttk.Label(lf4, text='文件名标注'), {'padx': (16, 6)}),
                  (ttk.Entry(lf4, textvariable=self.vars['o_prefix'], width=12), {}),
                  pady=4)
        self._row(lf4,
                  (ttk.Checkbutton(lf4, text='日期子文件夹', variable=self.vars['o_date']), {}),
                  (ttk.Checkbutton(lf4, text='保留原音频', variable=self.vars['o_audio']),
                   {'padx': (20, 0)}),
                  (ttk.Checkbutton(lf4, text='完成后自动关机(60秒,可取消)',
                                   variable=self.vars['shutdown']), {'padx': (20, 0)}),
                  (ttk.Label(lf4, text='输出=原名_标注.mp4(如 歌名_星光2x_插帧60fps);标注留空自动按模式生成,不覆盖旧文件',
                             style='Dim.TLabel'),
                   {'padx': (20, 0)}),
                  pady=2)

        # ── 开始/取消 + 进度 ──
        act = ttk.Frame(main)
        act.pack(fill='x', pady=(8, 2))
        self.btn_run = ttk.Button(act, text='开 始 处 理', style='Run.TButton',
                                  command=self._run)
        self.btn_run.pack(side='left')
        self.btn_cancel = ttk.Button(act, text='取消任务', command=self._cancel,
                                     state='disabled')
        self.btn_cancel.pack(side='left', padx=8)
        self.btn_noshut = ttk.Button(act, text='取消关机', command=self._abort_shutdown)
        # 平时隐藏,仅关机倒计时期间显示
        self.status_lbl = ttk.Label(act, textvariable=self.vars['status'],
                                    foreground=TX2, font=(FONT, 9))
        self.status_lbl.pack(side='left', padx=12)

        self.bar = ttk.Progressbar(main, maximum=100)
        self.bar.pack(fill='x', pady=(4, 2))
        self.step_lbl = ttk.Label(main, text='就绪', style='Dim.TLabel')
        self.step_lbl.pack(fill='x')

        # ── 日志 ──
        lf5 = ttk.Labelframe(main, text=' 引擎日志 ')
        lf5.pack(fill='both', expand=True, pady=4)
        # 日志行数按屏幕逻辑高度自适应:小屏压缩日志,优先保证参数区完整可见
        try:
            缩放 = max(1.0, self.root.winfo_fpixels('1i') / 96.0)
            屏逻辑高 = self.root.winfo_screenheight() / 缩放
        except Exception:
            屏逻辑高 = 1080
        日志行 = 6 if 屏逻辑高 >= 1400 else (5 if 屏逻辑高 >= 1200 else 3)
        self.log_txt = tk.Text(lf5, height=日志行, width=70, bg=LOG_BG, fg=LOG_FG, bd=0,
                               font=('Consolas', 9), state='disabled',
                               insertbackground=TX, wrap='none')
        ys = ttk.Scrollbar(lf5, command=self.log_txt.yview)
        self.log_txt.configure(yscrollcommand=ys.set)
        self.log_txt.pack(side='left', fill='both', expand=True, padx=(4, 0), pady=4)
        ys.pack(side='right', fill='y', pady=4)
        for tag, color in (('err', '#ff6b6b'), ('ok', '#57d98b'), ('tag', '#5ad1e6')):
            self.log_txt.tag_configure(tag, foreground=color)

        # ── 上次成品 ──
        last = ttk.Frame(main)
        last.pack(fill='x', pady=(0, 2))
        ttk.Label(last, text='上次成品:', style='Dim.TLabel').pack(side='left')
        self.last_lbl = ttk.Label(last, text='—', foreground=GOLD)
        self.last_lbl.pack(side='left', padx=6)
        ttk.Button(last, text='打开位置', width=9,
                   command=self._open_last).pack(side='right')

        self._on_mode()
        self.vars['u_scale'].trace_add('write', lambda *_: self._upd_size())
        self.vars['u_vram'].trace_add('write', lambda *_: (self._upd_seg(), self._upd_tune()))
        self.vars['runmode'].trace_add('write', lambda *_: (self._upd_seg(), self._upd_tune()))
        self.vars['seg'].trace_add('write', lambda *_: self._upd_seg())
        self.gpu_cb.bind('<<ComboboxSelected>>',
                         lambda *_: (self._upd_seg(), self._upd_tune()))
        self._upd_tune()
        # 窗口尺寸:优先恢复用户上次的尺寸(拖大过就不用每次再拖),并夹在屏幕内
        self.root.update_idletasks()
        rw, rh = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        屏宽, 屏高 = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        gw = min(rw + 16, 屏宽 - 16)
        gh = min(rh + 16, 屏高 - 60)
        记忆 = _load_config().get('win') or []
        try:
            if len(记忆) == 2 and int(记忆[0]) >= self.root.minsize()[0] \
                    and int(记忆[1]) >= self.root.minsize()[1]:
                gw, gh = min(int(记忆[0]), 屏宽 - 16), min(int(记忆[1]), 屏高 - 60)
        except Exception:
            pass
        self.root.geometry(f'{int(gw)}x{int(gh)}+60+40')

    # ---- 配置记忆 ----
    def _load_last(self):
        """恢复上次会话的参数(勾选/下拉/数值等);不恢复上次的输入路径/视频列表,
        避免残留路径被误当成待处理任务重复跑、多生成文件。失败逐项忽略。"""
        cfg = _load_config().get('last', {})
        if not cfg:
            return
        self._render_queue()

        # ① 模式
        if cfg.get('mode'):
            self.vars['mode'].set(cfg['mode'])
            self._on_mode()

        # ② 超分参数(模型存的是 id,回填显示名;兼容已是显示名的旧配置)
        if cfg.get('run_mode') in RUN_MODES:
            self.vars['runmode'].set(cfg['run_mode'])
        u = cfg.get('upscale') or {}
        if u:
            if u.get('model'):
                self.vars['u_model'].set(SLP_DISP.get(u['model'], u['model'])
                                         if u['model'] in SLP_DISP else u['model'])
            if u.get('scale'):
                self.vars['u_scale'].set(str(u['scale']))
            if u.get('fps'):
                self.vars['u_fps'].set(str(u['fps']))
            if u.get('strength'):
                self.vars['u_strength'].set(float(u['strength']))
                self.vars['u_strength_v'].set(f"{float(u['strength']):.1f}")
            if u.get('vram_set') is not None:
                self.vars['u_vram'].set(str(u['vram_set']))
            elif u.get('vram'):
                self.vars['u_vram'].set(str(u['vram']))
            if u.get('enc'):
                # 配置里存的是 'gpu'/'cpu',映射回下拉显示名
                v = u['enc']
                self.vars['enc'].set(
                    'GPU (h264_nvenc 快)' if v == 'gpu'
                    else 'CPU (h264_mf 兼容)' if v == 'cpu' else v)
            fv = u.get('fast_vae') or {}
            if fv:
                self.vars['fv_enable'].set(bool(fv.get('enabled')))
                if fv.get('mode') in FAST_VAE_MODE_DISP:
                    self.vars['fv_mode'].set(FAST_VAE_MODE_DISP[fv['mode']])
                if fv.get('desoft_on') is not None:
                    self.vars['fv_desoft_on'].set(bool(fv.get('desoft_on')))
                for key, var in (('desoft', 'fv_desoft'), ('sigma', 'fv_sigma'),
                                 ('thresh', 'fv_thresh')):
                    if fv.get(key) is not None:
                        self.vars[var].set(str(fv[key]))
                if fv.get('no_offload') is not None:
                    self.vars['fv_no_offload'].set(bool(fv.get('no_offload')))
            if u.get('gpu') not in (None, ''):
                g = u['gpu']
                if g == 'auto':
                    self.gpu_cb.current(0)
                else:
                    for i, gg in enumerate(GPUS):
                        if gg['driver_idx'] == int(g):
                            self.gpu_cb.current(i)
                            break

        # ③ 插帧参数
        fi = cfg.get('fi') or {}
        if fi:
            if fi.get('model'):
                self.vars['f_model'].set(FI_DISP.get(fi['model'], fi['model'])
                                         if fi['model'] in FI_DISP else fi['model'])
            for key, var in (('fps_in', 'f_fps_in'), ('fps_out', 'f_fps_out'),
                             ('slowmo', 'f_slowmo'), ('instances', 'f_inst'),
                             ('vram', 'f_vram'), ('rdt_sens', 'f_sens')):
                if fi.get(key) is not None:
                    self.vars[var].set(str(fi[key]))
            if fi.get('rdt_on') is not None:
                self.vars['f_rdt'].set(bool(fi['rdt_on']))
            if fi.get('scene') is not None:
                self.vars['f_scene'].set(bool(fi['scene']))

        # ③.5 自动二次放大
        sec = cfg.get('second') or {}
        if sec:
            self.vars['second_on'].set(bool(sec.get('enabled')))
            key = sec.get('model_key')
            if key in SECOND_BY_KEY:
                self.vars['second_model'].set(SECOND_BY_KEY[key][0])
            elif sec.get('model'):
                for label, skey, smodel, _sc in SECOND_MODELS:
                    if smodel == sec.get('model'):
                        self.vars['second_model'].set(label)
                        break
            self._upd_second()

        # ④ 其他
        if cfg.get('trim_frames') is not None:
            self.vars['trim'].set(str(cfg.get('trim_frames') or 0))
        if cfg.get('seg_seconds') is not None:
            self.vars['seg'].set(str(cfg.get('seg_seconds') or 0))

        # ⑤ 输出
        out = cfg.get('out') or {}
        if out.get('dir'):
            self.vars['o_dir'].set(out['dir'])
        if out.get('prefix'):
            # 旧版默认 'Topaz' 视同为空(自动按模式生成标注)
            self.vars['o_prefix'].set('' if out['prefix'] == 'Topaz' else out['prefix'])
        if out.get('date_sub') is not None:
            self.vars['o_date'].set(bool(out['date_sub']))
        if out.get('keep_audio') is not None:
            self.vars['o_audio'].set(bool(out['keep_audio']))
        if out.get('shutdown') is not None:
            self.vars['shutdown'].set(bool(out['shutdown']))

        # ⑥ 调优预设
        tu = cfg.get('tune_ui')
        if tu:
            if tu.get('preset') in TUNE_PRESETS:
                self.vars['tune'].set(tu['preset'])
            for k in ('chunk', 'conv', 'enc', 'dec'):
                if tu.get(k):
                    self.vars['tune_' + k].set(str(tu[k]))

    # ---- 交互 ----
    def _add_from_entry(self):
        """把输入框里的路径(单个文件或文件夹)加入列表;加入后立即清空输入框,不留残留路径。"""
        raw = self.vars['inpath'].get().strip().strip('"')
        if not raw:
            return
        if os.path.isdir(raw):
            files = [os.path.join(raw, n) for n in sorted(os.listdir(raw))
                     if os.path.splitext(n)[1].lower() in CLI_视频后缀
                     and os.path.isfile(os.path.join(raw, n))]
            if not files:
                messagebox.showinfo('添加视频', '这个文件夹里没有视频文件。', parent=self.root)
                return
        elif os.path.isfile(raw):
            files = [raw]
        else:
            messagebox.showwarning('添加视频', f'路径不存在:\n{raw}', parent=self.root)
            return
        self._queue_add(files)
        self.vars['inpath'].set('')

    def _browse_multi(self):
        files = filedialog.askopenfilenames(
            title='选择视频(可多选,加入列表后按序处理)',
            filetypes=[('视频文件', '*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts *.flv'),
                       ('所有文件', '*.*')])
        if files:
            self._queue_add([os.path.normpath(f) for f in files])
            self.vars['inpath'].set('')

    def _queue_add(self, files):
        """加入列表;已在待处理/运行中的同路径跳过,已完成/失败/取消的同路径重新入队;
        已有任务在跑时,新文件追加进运行中任务的待处理列表。加入后自动选中最后一项并探测。"""
        idx = {r['path']: i for i, r in enumerate(self._rows)}
        运行中 = bool(self.job and self.job.status == 'running')
        加了 = []
        for f in files:
            f = os.path.normpath(f)
            if not os.path.isfile(f):
                continue
            if f in idx:
                r = self._rows[idx[f]]
                if r['status'] in ('pending', 'running'):
                    continue          # 已在列表里等跑/在跑,不重复入队
                r['status'] = 'pending'
                self._console_line(f'[列表] 重新入队: {os.path.basename(f)}')
            else:
                idx[f] = len(self._rows)
                self._rows.append({'path': f, 'status': 'pending'})
            if 运行中:
                with self.job.pending_lock:
                    self.job.pending.append(f)
                self._console_line(f'[列表] 已追加: {os.path.basename(f)}(当前文件结束后自动开始)')
            加了.append(f)
        self._render_queue()
        if 加了:
            i = idx[加了[-1]]
            self.queue_list.selection_clear(0, 'end')
            self.queue_list.selection_set(i)
            self.queue_list.see(i)
            self._probe_async(self._rows[i]['path'])

    def _on_queue_select(self, _e=None):
        sel = self.queue_list.curselection()
        if sel and sel[0] < len(self._rows):
            self._probe_async(self._rows[sel[0]]['path'])

    def _sync_queue_view(self):
        """列表增删后刷新显示;没选中或选中的行变了就重新探测,列表空则清掉探测结果。"""
        self._render_queue()
        sel = self.queue_list.curselection()
        if sel and sel[0] < len(self._rows):
            self._probe_async(self._rows[sel[0]]['path'])
        elif self._rows:
            self.queue_list.selection_set(0)
            self._probe_async(self._rows[0]['path'])
        else:
            self._probe_async('')

    _IN_HINT = ('粘贴视频路径后回车(或点「添加到列表」)加入列表;「选择视频…」可一次选多个;'
                '选中列表里的文件查看分辨率/帧率/帧数/音轨')
    _QICON = {'pending': '', 'running': '▶ ', 'done': '✔ ',
              'failed': '✘ ', 'cancelled': '■ '}

    def _render_queue(self):
        选中 = set(self.queue_list.curselection())
        self.queue_list.delete(0, 'end')
        for i, r in enumerate(self._rows):
            阶段 = '② ' if r.get('stage') == 2 else ''
            self.queue_list.insert('end', f"{self._QICON.get(r['status'], '')}{阶段}{r['path']}")
            if r['status'] == 'done':
                self.queue_list.itemconfig('end', foreground='#6b6b6b')
            elif r['status'] == 'failed':
                self.queue_list.itemconfig('end', foreground='#c42b1c')
            elif r['status'] == 'running':
                self.queue_list.itemconfig('end', foreground='#005fb8')
        for i in 选中:
            if i < len(self._rows):
                self.queue_list.selection_set(i)

    def _queue_remove(self):
        for i in sorted(self.queue_list.curselection(), reverse=True):
            if i < len(self._rows) and self._rows[i]['status'] == 'pending':
                del self._rows[i]
        self._sync_queue_view()

    def _queue_move(self, 方向):
        选中 = sorted(self.queue_list.curselection())
        if len(选中) != 1:
            return
        i = 选中[0]
        j = i + 方向
        if not (0 <= j < len(self._rows)):
            return
        if self._rows[i]['status'] != 'pending' or self._rows[j]['status'] != 'pending':
            # 运行中任务的"待处理"区间内允许换位;已开始/已完成的不可动
            if not (self.job and self.job.status == 'running' and
                    self._rows[i]['status'] == 'pending' and self._rows[j]['status'] == 'pending'):
                return
        self._rows[i], self._rows[j] = self._rows[j], self._rows[i]
        self._render_queue()
        self.queue_list.selection_set(j)
        # 运行中:把重排同步进任务的真实待处理列表(pending 状态行 ↔ job.pending 同序)
        if self.job and self.job.status == 'running':
            with self.job.pending_lock:
                self.job.pending = [r['path'] for r in self._rows if r['status'] == 'pending']

    def _queue_clear_done(self):
        # 只清已出结果的行;正在跑和待处理的保留
        self._rows = [r for r in self._rows
                      if r['status'] in ('pending', 'running')]
        self._sync_queue_view()

    def _queue_clear(self):
        if any(r['status'] == 'running' for r in self._rows):
            return
        self._rows = []
        self._sync_queue_view()

    def _queue_items(self):
        return [r['path'] for r in self._rows
                if r['status'] == 'pending' and os.path.isfile(r['path'])]

    def _browse_dir(self):
        sel = self.queue_list.curselection()
        当前 = self._rows[sel[0]]['path'] if sel and sel[0] < len(self._rows) else ''
        start = self.vars['o_dir'].get() or (os.path.dirname(当前) if 当前 else '') or None
        p = filedialog.askdirectory(title='选择输出目录', initialdir=start)
        if p:
            self.vars['o_dir'].set(p)

    def _probe_async(self, path=None):
        path = (path if path is not None else self.vars['inpath'].get()).strip()
        self._probe_seq = getattr(self, '_probe_seq', 0) + 1
        seq = self._probe_seq
        self.info = None
        if not path:
            self.info_lbl.config(text=self._IN_HINT, foreground=TX2)
            return
        if not os.path.isfile(path):
            self.info_lbl.config(text=f'✘ 文件不存在: {path[:120]}', foreground=ERR)
            return
        self.info_lbl.config(text='探测中…', foreground=TX2)
        name = os.path.basename(path)
        def work():
            dbg = []
            try:
                info = probe_video(path, log=dbg.append)
            except Exception as e:
                info = {'error': str(e)}
            def done():
                if seq != self._probe_seq:      # 已经改选/删除了别的行,丢弃过期结果
                    return
                # 探测调试链路进控制台(成功也显示一行,失败显示全过程)
                if dbg:
                    self.log_txt.config(state='normal')
                    for l in dbg:
                        tag = 'err' if ('✘' in l or '失败' in l or '异常' in l) else 'tag'
                        self.log_txt.insert('end', l + '\n', tag or ())
                    self.log_txt.see('end')
                    self.log_txt.config(state='disabled')
                if 'error' in info:
                    self.info = None
                    self.info_lbl.config(text='✘ ' + info['error'], foreground=ERR)
                    return
                self.info = info
                self.info_lbl.config(foreground='#1b1b1b', text=(
                    f'{name} · {info["width"]}×{info["height"]} · {info["fps"]:g} fps · '
                    f'{info["frames"]} 帧 · {info["duration"]}s · {info["vcodec"]}'
                    + (f' · 有音轨({info["audio_codec"]})' if info['has_audio'] else ' · 无音轨')))
                if info['fps'] > 0:
                    self.vars['u_fps'].set(str(int(round(info['fps']))))
                    self.vars['f_fps_in'].set(str(info['fps']))
                self._upd_size()
            self.root.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def _on_mode(self):
        m = self.vars['mode'].get()
        if m == 'fi':
            self.p_fi.pack(fill='x', pady=4);  self.p_up.pack_forget()
            if hasattr(self, 'tune_cb'):
                self.tune_cb.state(['disabled'])
                self.tune_hint.config(text='仅作用于星光超分', foreground=TX2)
        else:
            self.p_up.pack(fill='x', pady=4)
            if m == 'chain':
                self.p_fi.pack(fill='x', pady=4)
            else:
                self.p_fi.pack_forget()
            if hasattr(self, 'tune_cb'):
                self.tune_cb.state(['!disabled'])
                self._upd_tune()
        self._upd_size()
        self._upd_seg()

    def _on_strength(self, val):
        v = round(float(val), 1)
        self.vars['u_strength_v'].set(f'{v:.1f}')

    def _set_target(self, target_short):
        """目标按钮:对齐平台 1080p/2K/4K 画幅(短边 1080/1440/2160)。
        按源片横竖屏自动选 16:9 平台画幅(横屏 1920×1080 等,竖屏 1080×1920 等),
        采用 contain 适配,保留原比例且不超出平台画幅;倍数夹在 1.0~4.0x。"""
        if not self.info or not self.info.get('width') or not self.info.get('height'):
            return
        s, _ow, _oh, fw, fh, note = resolution_scale(
            target_short, self.info['width'], self.info['height'])
        self.vars['u_scale'].set(f'{s:.4f}'.rstrip('0').rstrip('.'))
        self._upd_size()
        if note:
            self.vars['outsize'].set(self.vars['outsize'].get() + f' ({note})')

    def _upd_size(self, *_):
        if not self.info:
            self.vars['outsize'].set('')
            return
        try:
            s = float(self.vars['u_scale'].get())
        except ValueError:
            return
        w = round(self.info['width'] * s / 2) * 2
        h = round(self.info['height'] * s / 2) * 2
        self.vars['outsize'].set(f'→ {w}×{h}')
        self._upd_seg()

    def _gpu_idx(self):
        gsel = self.gpu_cb.get()
        if gsel.startswith('GPU '):
            try:
                return int(gsel.split(':')[0].replace('GPU ', '').strip())
            except ValueError:
                return 'auto'
        return 'auto'

    def _vram_effective(self):
        """当前 UI 设置下本任务生效的显存预算(GiB) = min(显存上限, 总显存 − 模式预留)。"""
        try:
            raw = float(self.vars['u_vram'].get() or 96)
        except (TypeError, ValueError):
            raw = 96.0
        return run_budget_gb(self.vars['runmode'].get(), raw, self._gpu_idx())

    def _out_mpx(self):
        """输出分辨率面积(百万像素);未探测到输入/倍率非法时 None。"""
        if not self.info or not self.info.get('width'):
            return None
        try:
            s = float(self.vars['u_scale'].get())
        except (TypeError, ValueError):
            return None
        w = round(self.info['width'] * s / 2) * 2
        h = round(self.info['height'] * s / 2) * 2
        return w * h / 1e6 if w > 0 and h > 0 else None

    def _tune_now(self):
        """按当前 UI(预设/自定义/运行模式/输出面积)算出的调优注入参数;None=原生。
        _collect() 与提示行共用这一份,所见即所跑。"""
        preset = self.vars['tune'].get()
        custom = None
        if preset == TUNE_PRESETS[3]:
            et = int(float(self.vars['tune_enc'].get() or 512))
            dt = int(float(self.vars['tune_dec'].get() or 384))
            custom = {'chunk': int(float(self.vars['tune_chunk'].get() or 33)),
                      'conv': int(float(self.vars['tune_conv'].get() or 4)),
                      'enc_tile': et, 'enc_overlap': max(8, et // 8),
                      'dec_tile': dt, 'dec_overlap': max(8, dt // 8)}
        return tune_settings(preset, custom, self._gpu_idx(),
                             self._vram_effective(), self._out_mpx())

    def _upd_second(self, *_):
        """二次放大开关打开后才允许选第二遍模型。"""
        if not hasattr(self, 'second_cb'):
            return
        self.second_cb.state(['!disabled'] if self.vars['second_on'].get()
                             else ['disabled'])

    def _fast_vae_now(self):
        """当前 UI 的 Fast 3 VAE 混合配置。"""
        def _num(var, default):
            try:
                return float(self.vars[var].get())
            except (TypeError, ValueError):
                return default
        mode = FAST_VAE_MODE_ID.get(self.vars['fv_mode'].get(), 'both')
        return {'enabled': bool(self.vars['fv_enable'].get()),
                'mode': mode,
                'desoft_on': bool(self.vars['fv_desoft_on'].get()),
                'desoft': _num('fv_desoft', 0.35),
                'sigma': _num('fv_sigma', 1.2),
                'thresh': _num('fv_thresh', 0.0),
                'no_offload': bool(self.vars['fv_no_offload'].get())}

    def _upd_vram_hint(self, *_):
        """显存上限旁的动态提示:生效值 = min(显存上限, 总显存 − 运行模式预留)。"""
        if not hasattr(self, 'vram_hint'):
            return
        rm = self.vars['runmode'].get()
        total = gpu_vram_gb(self._gpu_idx())
        eff = self._vram_effective()
        rsv = RUN_RESERVE_GB.get(rm, 0.0)
        try:
            raw = float(self.vars['u_vram'].get() or 96)
        except (TypeError, ValueError):
            raw = 96.0
        if raw < 90 and raw <= total - rsv + 1e-6:
            src_ = f'手动上限 {raw:.1f}'
        else:
            src_ = f'总 {total:.1f} − 预留 {rsv:.1f}'
        tip = (('96=不设限 · ' if raw >= 90 else '')
               + f'生效 {eff:.1f}GiB({src_};'
               + ('浏览器/桌面常驻' if rm == RUN_DAILY else '独占 GPU') + ')')
        self.vram_hint.config(text=tip)

    def _upd_seg(self, *_):
        """分段秒数输入框旁的动态提示。"""
        if not hasattr(self, 'seg_hint'):
            return
        self._upd_vram_hint()
        if self.vars['mode'].get() == 'fi':
            # 插帧永远整片单趟:流式处理显存恒定,分段无益还丢接缝帧
            self.seg_spin.state(['disabled'])
            self.seg_hint.config(text='插帧为流式处理,不分段', foreground=TX2)
            self._upd_tune()
            return
        self.seg_spin.state(['!disabled'])
        chain = self.vars['mode'].get() == 'chain'
        prefix = '分段只切超分,合并后再整片插帧; ' if chain else ''
        try:
            v = float(self.vars['seg'].get() or 0)
        except ValueError:
            v = 0
        if v > 0:
            if self.info and self.info.get('duration'):
                n = max(1, int(-(-self.info['duration'] // v)))
                self.seg_hint.config(text=prefix + f'手动 {v:g}s/段 · 共 {n} 段', foreground=GOLD)
            else:
                self.seg_hint.config(text=prefix + f'手动 {v:g}s/段', foreground=GOLD)
            return
        if not self.info or not self.vars['u_scale'].get():
            self.seg_hint.config(text='0=按显存自动', foreground=TX2)
            return
        try:
            s = float(self.vars['u_scale'].get())
            w = round(self.info['width'] * s / 2) * 2
            h = round(self.info['height'] * s / 2) * 2
            sec = auto_seg_seconds(self._vram_effective(),
                                   self._gpu_idx(), w, h)
            msg = prefix + f'0=自动 ≈{sec}s/段'
            if self.info.get('duration'):
                msg += f' · 全程约 {max(1, int(-(-self.info["duration"] // sec)))} 段'
            self.seg_hint.config(text=msg, foreground=GOLD)
        except Exception:
            self.seg_hint.config(text='0=按显存自动', foreground=TX2)

    def _upd_tune(self, *_):
        """调优预设的动态提示 + 自定义行显隐 + 验证状态。"""
        if not hasattr(self, 'tune_hint'):
            return
        self._upd_vram_hint()
        cache = get_tune_cache()
        if cache and cache.get('ok'):
            vtag = f"✓已验证({cache.get('checked_at', '')}) · "
        elif cache is not None:
            vtag = '✗验证失败 · '
        else:
            vtag = ''
        preset = self.vars['tune'].get()
        vram = self._vram_effective()
        mpx = self._out_mpx()
        if preset == TUNE_PRESETS[2]:                    # 保守省显存
            self.tune_custom.pack(fill='x', pady=(0, 4))
            self.tune_hint.config(
                text=vtag + f'块33+VAE上限{max(2, int(vram * 0.4))}G+tile 512/384 · 省显存档'
                            f'(大输出/显存紧时比原生更快)',
                foreground=GOLD)
            return
        if preset == TUNE_PRESETS[3]:                    # 自定义
            self.tune_custom.pack(fill='x', pady=(0, 4))
            self.tune_hint.config(text=vtag + f'块窗须为 4n+1(33/49/121~{SLP_TUNE_CHUNK_MAX});tile 过大会显存溢出变慢',
                                  foreground=TX2)
            return
        self.tune_custom.pack_forget()
        if preset == TUNE_PRESETS[1]:                    # 原生
            self.tune_hint.config(text=vtag + '不注入 · 引擎出厂参数(块121/tile640-480)', foreground=TX2)
            return
        # 自动:与任务实际注入用同一套计算(_tune_now),所见即所跑
        tune = self._tune_now()
        if tune is None:
            if mpx:
                txt = (f'生效显存 {vram:.1f}G:原生块121 装得下(需≈{_tune_need_gb(mpx, 121):.0f}G)'
                       f' → 保持原生(不注入)')
            else:
                txt = f'生效显存 {vram:.1f}G → 保持原生(不注入;探测到输出后按面积自动判档)'
            self.tune_hint.config(text=vtag + txt, foreground=OK)
            return
        ck = tune.get('PIX_CHUNK')
        cap = tune.get('VAE_CONV_MAX_MEM')
        use_gb = _tune_need_gb(mpx, ck) if mpx else 0.0
        if mpx and ck and 121 < ck <= SLP_TUNE_CHUNK_MAX:
            why = (f'输出 {mpx:.1f}MP · {vram:.1f}G 预算 → 放大块到 {ck}'
                   f'(估≈{use_gb:.1f}G,吃满对应模式预算)')
        elif mpx:
            why = (f'输出 {mpx:.1f}MP 原生块121 需≈{_tune_need_gb(mpx, 121):.1f}G > {vram:.1f}G'
                   f' → 降到块{ck}(估≈{use_gb:.1f}G)')
        else:
            why = f'尚未探测输出,先按显存 {vram:.1f}G 分档 → 块{ck}'
        txt = f'{why} + VAE上限 {cap}G' + (' + tile 512/384' if tune.get('DEC_TILE') else '')
        self.tune_hint.config(
            text=(vtag if vtag else '未验证(首跑自动验/点「测试注入」) · ') + txt, foreground=GOLD)

    def _upd_fv(self, *_):
        """Fast 3 VAE 混合提示:引擎是否带 slf3/注入组件是否齐全。"""
        if not hasattr(self, 'fv_hint'):
            return
        comp = (SLPTUNE_DIR / 'sitecustomize.py').is_file() \
            and (SLPTUNE_DIR / 'slpfastvae.py').is_file()
        if not comp:
            self.fv_hint.config(text='✗ 缺少 slptune/slpfastvae.py 注入组件',
                                foreground=ERR)
            return
        if not fast_vae_supported():
            self.fv_hint.config(
                text='当前引擎未检测到 slf3 模块(Topaz 20261208.0+ 才带 Fast 3 VAE);'
                     '开启后会记录回退原生 VAE,不影响正常出片',
                foreground=WARN)
            return
        self.fv_hint.config(
            text='✓ 引擎支持 Fast 3 VAE;开启后 slp-26 采样 + slf-3 轻量 VAE(127.1M fp16)编解码;'
                 '柔化=解码后负向 unsharp,强度 0.2~0.5 可压 Fast 解码的过锐细节',
            foreground=OK)

    def _test_tune(self):
        """一键注入实测:后台跑 6 帧真任务,完成后弹窗+更新提示(任意机器可用)。"""
        self.tune_test_btn.state(['disabled'])
        self.vars['status'].set('注入测试中(约1分钟,加载模型)…')
        lines = []

        def log(msg):
            lines.append(msg)

        def work():
            ok, detail = verify_tune(log)

            def done():
                self.tune_test_btn.state(['!disabled'])
                self.vars['status'].set(f'注入测试: {"✓ " + detail if ok else "✘ " + detail}')
                self._upd_tune()
                for l in lines[-8:]:
                    self.log_txt.config(state='normal')
                    self.log_txt.insert('end', l + '\n', 'tag' if '[slp-tune]' in l else ())
                    self.log_txt.see('end')
                    self.log_txt.config(state='disabled')
                messagebox.showinfo(
                    '注入测试' if ok else '注入测试失败',
                    ('✓ ' + detail + '\n引擎签名已记忆,Topaz 未升级就不再重测。'
                     if ok else '✘ ' + detail + '\n详见下方日志;调优将按原生参数运行。'),
                    parent=self.root)
            self.root.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def _collect(self):
        enc = 'gpu' if self.vars['enc'].get().startswith('GPU') else 'cpu'
        gpu = self._gpu_idx()
        preset = self.vars['tune'].get()
        run_mode = self.vars['runmode'].get()
        vram_raw = float(self.vars['u_vram'].get() or 96)
        vram_eff = run_budget_gb(run_mode, vram_raw, gpu)   # 模式预留已扣掉,后续全用生效值
        tune = self._tune_now()
        # fps 净化: 空/0/非法值自动回填(输入=探测值或24, 输出=输入×2.5取整), 不让 0 透传进引擎
        try:
            fps_in_v = float(self.vars['f_fps_in'].get() or 0)
        except ValueError:
            fps_in_v = 0.0
        if fps_in_v <= 0:
            fps_in_v = float(self.info['fps']) if (self.info and self.info.get('fps')) else 24.0
        try:
            fps_out_v = float(self.vars['f_fps_out'].get() or 0)
        except ValueError:
            fps_out_v = 0.0
        if fps_out_v <= 0:
            fps_out_v = max(60.0, fps_in_v * 2.5)
        # 列表是唯一输入来源:只处理列表里待处理(pending)的文件,不读输入框/不恢复残留
        inputs = self._queue_items()
        return {
            'mode': self.vars['mode'].get(),
            'run_mode': run_mode,
            'input': inputs[0] if inputs else '',
            'inputs': inputs,
            'trim_frames': int(float(self.vars['trim'].get() or 0)),
            'seg_seconds': 0 if self.vars['mode'].get() == 'fi'
                else int(float(self.vars['seg'].get() or 0)),
            'upscale': {'model': SLP_ID.get(self.vars['u_model'].get(),
                                            self.vars['u_model'].get()),
                        'scale': float(self.vars['u_scale'].get() or 2.0),
                        'fps': int(float(self.vars['u_fps'].get() or 24)),
                        'strength': round(float(self.vars['u_strength'].get()), 1),
                        'vram': vram_eff, 'vram_set': vram_raw,
                        'enc': enc, 'gpu': gpu, 'tune': tune,
                        'fast_vae': self._fast_vae_now()},
            'fi': {'model': FI_ID.get(self.vars['f_model'].get(),
                                      self.vars['f_model'].get()),
                   'fps_in': round(fps_in_v, 3),
                   'fps_out': round(fps_out_v, 3),
                   'slowmo': float(self.vars['f_slowmo'].get() or 1.0),
                   'instances': int(float(self.vars['f_inst'].get() or 2)),
                   'vram': float(self.vars['f_vram'].get() or 0.85),
                   'rdt_on': self.vars['f_rdt'].get(),
                   'rdt_sens': int(float(self.vars['f_sens'].get() or 5)),
                   'scene': self.vars['f_scene'].get(),
                   'enc': enc, 'gpu': gpu},
            'out': {'dir': self.vars['o_dir'].get().strip(),
                    'prefix': self.vars['o_prefix'].get().strip(),
                    'date_sub': self.vars['o_date'].get(),
                    'keep_audio': self.vars['o_audio'].get(),
                    'shutdown': self.vars['shutdown'].get()},
            'second': {'enabled': bool(self.vars['second_on'].get())
                                  and self.vars['mode'].get() in ('upscale', 'chain'),
                       'model_key': SECOND_KEY_BY_DISP.get(
                           self.vars['second_model'].get(),
                           self.vars['second_model'].get())},
            'tune_ui': {'preset': preset,
                        'chunk': self.vars['tune_chunk'].get(),
                        'conv': self.vars['tune_conv'].get(),
                        'enc': self.vars['tune_enc'].get(),
                        'dec': self.vars['tune_dec'].get()},
        }

    def _run(self):
        params = self._collect()
        # 列表里没有待处理项但有已完成/失败项时,需用户明确确认才重置重跑
        if not params['inputs'] and any(
                r['status'] in ('done', 'failed', 'cancelled') for r in self._rows):
            if messagebox.askokcancel('重新处理',
                                      '列表里没有待处理的文件。\n把已完成的和失败的行都重置为待处理并重新处理?\n(会再生成一份输出)',
                                      parent=self.root):
                self._rows = [r for r in self._rows if r.get('stage') != 2]
                for r in self._rows:
                    if r['status'] in ('done', 'failed', 'cancelled'):
                        r['status'] = 'pending'
                self._render_queue()
                params = self._collect()
            else:
                return
        if not params['inputs']:
            messagebox.showinfo('请先添加视频',
                                '列表里没有待处理的视频。\n请粘贴路径回车,或点「选择视频…」加入列表。',
                                parent=self.root)
            return
        err = _validate(params)
        if err:
            messagebox.showwarning('参数有误', err, parent=self.root)
            return
        job, e2 = start_job(params)
        if e2:
            messagebox.showinfo('请稍候', e2, parent=self.root)
            return
        self.job = job
        self.shown_log_n = 0
        self.log_txt.config(state='normal')
        self.log_txt.delete('1.0', 'end')
        self.log_txt.config(state='disabled')
        self.btn_run.config(state='disabled')
        self.btn_cancel.config(state='normal')
        self.vars['status'].set('启动中…')
        if self._shutdown_pending:
            self._abort_shutdown()          # 旧任务的关机倒计时作废
        self.btn_noshut.pack_forget()
        cfg = _load_config()
        cfg['last'] = params
        _save_config(cfg)          # 合并写入,不得覆盖 engine/tune_check/perf 等其他段

    def _cancel(self):
        if self.job and self.job.status == 'running':
            if messagebox.askokcancel('取消', '确定取消当前任务?', parent=self.root):
                self.job.kill_tree()

    # ---- 引擎状态 / 手动选择 ----
    def _refresh_engine_ui(self):
        """刷新标题栏引擎状态、GPU 下拉、分段/调优提示(引擎变更后调用)。"""
        st = engine_status()
        if st['ok']:
            self.eng_lbl.config(text=f'引擎 OK · {st["gpus"][0]["name"] if st["gpus"] else "无N卡"}',
                                foreground=OK)
        else:
            self.eng_lbl.config(text='引擎不完整: ' + '; '.join(st['errors'])[:90],
                                foreground=ERR)
        if hasattr(self, 'gpu_cb'):
            self.gpu_cb['values'] = ['Auto (自动)'] + [
                f'GPU {g["driver_idx"]}: {g["name"]}' for g in GPUS]
            try:
                self.gpu_cb.current(0)
            except Exception:
                pass
            self._upd_seg()
            self._upd_tune()
            self._upd_fv()

    def _engine_dialog(self):
        """引擎设置:自动检测失败时可手动指定 Topaz 安装目录与模型库(持久记忆)。"""
        win = tk.Toplevel(self.root)
        win.title('引擎设置')
        win.transient(self.root)
        win.resizable(False, False)
        body = ttk.Frame(win, padding=14)
        body.pack(fill='both', expand=True)

        st = engine_status()
        cur = _cfg_engine()
        ttk.Label(body, text='自动检测: ' + ('✓ 完整' if st['ok'] else '✗ ' + '; '.join(st['errors'])),
                  foreground=OK if st['ok'] else ERR, wraplength=430,
                  justify='left').grid(row=0, column=0, columnspan=3, sticky='w', pady=(0, 10))

        def status_cell(row, ok, text):
            ttk.Label(body, text=text, foreground=OK if ok else TX2,
                      font=(FONT, 8), wraplength=430, justify='left'
                      ).grid(row=row, column=0, columnspan=3, sticky='w')

        ttk.Label(body, text='安装目录(须含 neuroserver\\neuroserver.exe 与 ffmpeg.exe,ffmpeg 在根目录或 bin\\ 均可)').grid(
            row=1, column=0, columnspan=3, sticky='w')
        e_install = ttk.Entry(body, width=52)
        e_install.grid(row=2, column=0, sticky='we', pady=(2, 2))
        e_install.insert(0, str(INSTALL) if INSTALL else cur.get('install_dir', ''))
        l_install = ttk.Label(body, text='', font=(FONT, 8))

        def pick_install():
            p = filedialog.askdirectory(title='选择 Topaz Video 安装目录', parent=win)
            if p:
                e_install.delete(0, 'end')
                e_install.insert(0, p)
                upd_install()
        ttk.Button(body, text='浏览…', command=pick_install).grid(
            row=2, column=1, padx=(6, 0))

        def upd_install(*_):
            p = e_install.get().strip()
            l_install.config(text='✓ 有效安装目录' if _valid_install(p)
                             else ('留空=自动检测' if not p else '✗ 缺 neuroserver\\neuroserver.exe 或 ffmpeg.exe(根目录/bin\\)'),
                             foreground=OK if _valid_install(p) else (TX2 if not p else ERR))
        e_install.bind('<KeyRelease>', upd_install)
        l_install.grid(row=3, column=0, columnspan=3, sticky='w')

        ttk.Label(body, text='模型库(须含 slp26 或 slp25 子目录;星光权重所在)').grid(
            row=4, column=0, columnspan=3, sticky='w', pady=(10, 0))
        e_store = ttk.Entry(body, width=52)
        e_store.grid(row=5, column=0, sticky='we', pady=(2, 2))
        e_store.insert(0, str(MODEL_STORE) if MODEL_STORE else cur.get('model_store', ''))
        l_store = ttk.Label(body, text='', font=(FONT, 8))

        def pick_store():
            p = filedialog.askdirectory(title='选择模型库目录(含 slp26/ 的 models 目录)',
                                        parent=win)
            if p:
                e_store.delete(0, 'end')
                e_store.insert(0, p)
                upd_store()
        ttk.Button(body, text='浏览…', command=pick_store).grid(
            row=5, column=1, padx=(6, 0))

        def upd_store(*_):
            p = e_store.get().strip()
            l_store.config(text='✓ 有效模型库' if _valid_model_store(p)
                           else ('留空=自动检测' if not p else '✗ 未找到 slp26/slp25 子目录'),
                           foreground=OK if _valid_model_store(p) else (TX2 if not p else ERR))
        e_store.bind('<KeyRelease>', upd_store)
        l_store.grid(row=6, column=0, columnspan=3, sticky='w')

        body.columnconfigure(0, weight=1)
        upd_install()
        upd_store()

        btns = ttk.Frame(body)
        btns.grid(row=7, column=0, columnspan=3, sticky='e', pady=(14, 0))

        def save():
            cfg = _load_config()
            cfg['engine'] = {'install_dir': e_install.get().strip(),
                             'model_store': e_store.get().strip()}
            _save_config(cfg)
            refresh_engine()
            self._refresh_engine_ui()
            win.destroy()

        def reset():
            cfg = _load_config()
            cfg.pop('engine', None)
            _save_config(cfg)
            refresh_engine()
            self._refresh_engine_ui()
            win.destroy()

        ttk.Button(btns, text='保存', command=save).pack(side='left', padx=4)
        ttk.Button(btns, text='恢复自动检测', command=reset).pack(side='left', padx=4)
        ttk.Button(btns, text='取消', command=win.destroy).pack(side='left', padx=4)
        win.grab_set()

    def _open_last(self):
        p = self.last_lbl.cget('text')
        if p and p != '—' and os.path.isfile(p):
            subprocess.Popen(['explorer', '/select,', os.path.normpath(p)])

    # ---- 完成后自动关机 ----
    def _console_line(self, text, tag='tag'):
        """往日志控制台直接插一行(任务已结束、job.logf 不再被渲染时用)。"""
        self.log_txt.config(state='normal')
        self.log_txt.insert('end', text + '\n', tag or ())
        self.log_txt.see('end')
        self.log_txt.config(state='disabled')

    def _maybe_start_second_pass(self, job):
        """第一遍成功后,把成功输出自动重新加入队列做第二遍超分。
        返回 True=已启动第二遍, 'wait'=上一任务还在收尾, False=不启动。"""
        sec = (job.params or {}).get('second') or {}
        if not sec.get('enabled'):
            return False
        params2, outs, msg = build_second_params(job)
        if not outs:
            if msg:
                self._console_line(msg, 'tag')
            return False
        if Job.active is not None:
            return 'wait'
        err = _validate(params2)
        if err:
            self._console_line(f'[二次] 启动失败: {err}', 'err')
            return False
        for pth in outs:
            if not any(r['path'] == pth and r.get('stage') == 2 for r in self._rows):
                self._rows.append({'path': pth, 'status': 'pending', 'stage': 2})
        self._render_queue()
        job2, e2 = start_job(params2)
        if not job2 or e2:
            for r in self._rows:
                if r.get('stage') == 2 and r['status'] == 'pending':
                    r['status'] = 'failed'
            self._render_queue()
            self._console_line(f'[二次] 启动失败: {e2 or "未知错误"}', 'err')
            return False
        self.job = job2
        self.shown_log_n = 0
        self.btn_run.config(state='disabled')
        self.btn_cancel.config(state='normal')
        self._console_line(f'[二次] 第一遍完成,开始二次放大 ({msg} · {len(outs)} 个,只超分)…', 'tag')
        self.vars['status'].set(f'第一遍完成,开始二次放大 ({len(outs)} 个)…')
        self.status_lbl.config(foreground=TX)
        return True

    def _maybe_shutdown(self, job):
        """任务成功且勾选了自动关机 → 计划 60 秒倒计时(失败/取消不触发)。"""
        if not self.vars['shutdown'].get():
            return
        try:
            r = subprocess.run(['shutdown', '/s', '/t', '60',
                                '/c', 'Topaz星光UI: 任务完成,60秒后关机'],
                               capture_output=True, text=True, timeout=15,
                               creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            r = None
            job.logf(f'[关机] 计划失败: {type(e).__name__}: {e}')
            self._console_line(f'[关机] 计划失败: {e}', 'err')
        if r is not None and r.returncode == 0:
            self._shutdown_pending = True
            job.logf('[关机] 已计划 60 秒后自动关机 —— 点「取消关机」可中止')
            self._console_line('[关机] 已计划 60 秒后自动关机 —— 点「取消关机」可中止')
            self.btn_noshut.pack(side='left', padx=(0, 8))
            self.vars['status'].set(f'✔ 完成 ({job.elapsed()}s) · 60秒后自动关机')
            self.status_lbl.config(foreground=WARN)
        elif r is not None:
            job.logf('[关机] 计划失败: ' + (r.stderr or '').strip()[:120])
            self._console_line('[关机] 计划失败: ' + (r.stderr or '').strip()[:120], 'err')

    def _abort_shutdown(self):
        """中止已计划的自动关机。"""
        try:
            subprocess.run(['shutdown', '/a'], capture_output=True, text=True,
                           timeout=15, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        self._shutdown_pending = False
        self.btn_noshut.pack_forget()
        self._console_line('[关机] 已取消自动关机', 'ok')
        self.vars['status'].set('已取消自动关机')
        self.status_lbl.config(foreground=OK)

    def _on_close(self):
        if self.job and self.job.status == 'running':
            if not messagebox.askokcancel('退出', '任务正在运行,退出会取消任务。确定退出?',
                                          parent=self.root):
                return
            self.job.kill_tree()
        try:
            # 退出时把当前全部 UI 参数与窗口尺寸落盘(下次打开原样恢复)
            cfg = _load_config()
            cfg['last'] = self._collect()
            cfg['win'] = [self.root.winfo_width(), self.root.winfo_height()]
            _save_config(cfg)
        except Exception:
            pass
        self.root.destroy()

    # ---- 轮询刷新 ----
    def _poll(self):
        job = self.job
        if job is not None:
            logs = list(job.log)
            if len(logs) > self.shown_log_n:
                self.log_txt.config(state='normal')
                for line in logs[self.shown_log_n:]:
                    tag = ''
                    if '✘' in line or 'Error' in line or 'error' in line:
                        tag = 'err'
                    elif '✔' in line:
                        tag = 'ok'
                    elif line.startswith('[') and ('超分]' in line or '插帧]' in line
                                                   or '合成]' in line or '试跑]' in line):
                        tag = 'tag'
                    self.log_txt.insert('end', line + '\n', tag or ())
                # 内存友好: 只保留最近 400 行
                n = int(self.log_txt.index('end-1c').split('.')[0])
                if n > 400:
                    self.log_txt.delete('1.0', f'{n - 400}.0')
                self.log_txt.see('end')
                self.log_txt.config(state='disabled')
                self.shown_log_n = len(logs)
            cur = next((s for s in job.steps if s['status'] == 'running'), None)
            self.bar['value'] = job.overall()
            # 同步队列行状态:已完成的打 ✔/✘,当前文件标 ▶
            if job.queue_done or job.current_file:
                done_map = {pth: s for pth, s, *_ in job.queue_done}
                for r in self._rows:
                    if r['path'] in done_map:
                        r['status'] = done_map[r['path']]
                    elif r['path'] == job.current_file and r['status'] == 'pending':
                        r['status'] = 'running'
                self._render_queue()
            队列前缀 = ''
            if job.total > 1:
                name = os.path.basename(job.current_file or '')
                队列前缀 = f'[{job.idx + 1}/{job.total} {name[:28]}] '
            if cur:
                seta = job.step_eta()
                eta_txt = f' — {cur["pct"]}%' + (f' · 剩~{seta:.0f}s' if seta else '')
                self.step_lbl.config(text=队列前缀 + cur['name'] + eta_txt
                                     + (f' · {cur["note"]}' if cur['note'] else ''))
                oeta = job.overall_eta()
                ot = f' · 预计剩 {oeta:.0f}s' if oeta else ''
                self.vars['status'].set(f'运行中 · {job.elapsed()}s{ot}')
            if job.status != 'running':
                self.btn_run.config(state='normal')
                self.btn_cancel.config(state='disabled')
                if job.status == 'done':
                    成功 = sum(1 for _, s, *_ in job.queue_done if s == 'done')
                    失败 = sum(1 for _, s, *_ in job.queue_done if s == 'failed')
                    if job.total > 1:
                        摘 = f'✔ 队列完成: 成功 {成功}/{job.total}'
                        if 失败:
                            摘 += f'(失败 {失败},明细见日志)'
                        self.vars['status'].set(摘 + f' · {job.elapsed()}s')
                    else:
                        self.vars['status'].set(f'✔ 完成 ({job.elapsed()}s)')
                    self.status_lbl.config(foreground=OK if not 失败 else WARN)
                    self.step_lbl.config(text='全部步骤完成')
                    self.last_lbl.config(text=job.output or '—')
                    self.bar['value'] = 100
                    二次 = self._maybe_start_second_pass(job)
                    if 二次 == 'wait':
                        self.root.after(400, self._poll)
                        return
                    if 二次:
                        self.root.after(400, self._poll)
                        return
                    self._maybe_shutdown(job)
                elif job.status == 'cancelled':
                    self.vars['status'].set('已取消')
                    self.status_lbl.config(foreground=WARN)
                    self.step_lbl.config(text='任务已取消')
                else:
                    self.vars['status'].set('✘ 失败')
                    self.status_lbl.config(foreground=ERR)
                    self.step_lbl.config(text=job.error or '')
                    messagebox.showerror('任务失败', job.error or '未知错误', parent=self.root)
                # 任务结束:没跑到的/停在运行中的行不再保持待处理,避免下次点开始被顺带重跑
                if any(r['status'] in ('pending', 'running') for r in self._rows):
                    for r in self._rows:
                        if r['status'] in ('pending', 'running'):
                            r['status'] = 'cancelled'
                    self._render_queue()
                self.job = None
        self.root.after(400, self._poll)


# ===========================================================================
# main
# ===========================================================================

# ===========================================================================
# CLI 模式:AI / 命令行直接调用
#   Topaz星光CLI.exe 文件1 [文件2 ...] [选项]
#   python topaz_ui.py 文件1 ... [选项]
# 默认 chain(超分+插帧);输出=各输入文件所在目录(不建日期子文件夹)
# ===========================================================================

CLI_视频后缀 = {'.mp4', '.mov', '.mkv', '.avi', '.webm', '.m4v', '.ts', '.flv'}


def cli_main(argv):
    import argparse
    p = argparse.ArgumentParser(
        prog='Topaz星光CLI',
        description='Topaz 星光命令行:视频超分(星光) + 插帧(Aion/Apollo),'
                    '直接调用本机 Topaz Video 引擎。默认 超分+插帧,输出到输入文件同目录。',
        epilog='示例:\n'
               '  Topaz星光CLI a.mp4 b.mp4            超分x2+插帧60fps\n'
               '  Topaz星光CLI 目录 --mode upscale --resolution 4k   目标 4K(横竖屏自动)\n'
               '  Topaz星光CLI a.mp4 --resolution 1080p --fps-out 60\n'
               '  Topaz星光CLI a.mp4 --scale 1.5 --fps-out 48 --model slm',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('inputs', nargs='*',
                   help='输入视频,可多个;传目录则自动收集其中的视频文件')
    p.add_argument('--mode', choices=['chain', 'upscale', 'fi'], default='chain',
                   help='chain=超分+插帧(默认) | upscale=仅超分 | fi=仅插帧')
    scale_group = p.add_mutually_exclusive_group()
    scale_group.add_argument('--scale', type=float, default=None,
                             help='超分倍数 1.0~4.0(默认 2.0;与 --resolution 二选一)')
    scale_group.add_argument('--resolution', choices=['1080p', '2k', '4k'],
                             help='平台目标分辨率:1080p/2k/4k=短边 1080/1440/2160;'
                                  '按每个输入自动横/竖屏并适配 16:9 平台画幅,保比例、不超框、不浪费像素')
    p.add_argument('--fps-out', type=float, default=60, help='插帧输出帧率(默认 60)')
    p.add_argument('--fps-in', type=float, default=0,
                   help='插帧输入帧率(默认 0=自动探测;chain 模式总是自动)')
    p.add_argument('--model', default='slp-26',
                   help='超分模型 id: slp-26(星光2.6)/slm(星光Mini)/astra/astrahq/astrasharp/astrafast')
    p.add_argument('--fi-model', default='aion-1',
                   help='插帧模型 id: aion-1(推荐)/apo-8/chr-2/apf-2/chf-3')
    p.add_argument('--strength', type=float, default=1.0,
                   help='增强强度 0.5~1.5(默认 1.0)')
    p.add_argument('--vram', type=float, default=96, help='显存上限 GiB(默认 96=不设限;实际再按 --run-mode 预留封顶)')
    p.add_argument('--run-mode', choices=['daily', 'full'], default='full',
                   help='daily=日常(总显存−3G 留给浏览器/桌面,子进程降 CPU 优先级) | full=全力(默认,总显存−1G)')
    p.add_argument('--gpu', default='auto', help='auto(默认)或 GPU 驱动号 0/1/…')
    p.add_argument('--tune', choices=['auto', 'native', 'conservative'], default='auto',
                   help='引擎调优预设(默认 auto=按显存自动)')
    p.add_argument('--fast-vae', action='store_true',
                   help='启用 Fast 3 VAE 混合:slp-26 采样 + slf-3 轻量 VAE(仅星光2.6,需引擎 20261208.0+)')
    p.add_argument('--fast-vae-mode', choices=['both', 'encoder', 'decoder'], default='both',
                   help='Fast VAE 替换范围:both=编码+解码(默认) | encoder | decoder')
    p.add_argument('--fast-vae-desoft', type=float, default=0.0,
                   help='Fast VAE 解码后细节柔化强度 0~1(默认 0=关闭;0.2~0.5 接近星光1档观感)')
    p.add_argument('--fast-vae-desoft-sigma', type=float, default=1.2,
                   help='柔化高斯半径 σ(默认 1.2,范围 0.3~6.0)')
    p.add_argument('--fast-vae-desoft-thresh', type=float, default=0.0,
                   help='柔化微纹理相对阈值(默认 0=等比例衰减;>0 保护强边缘)')
    p.add_argument('--vae-no-offload', action='store_true',
                   help='大显存实验:禁止 VAE/中间张量 offload 到 CPU')
    p.add_argument('--seg', type=float, default=0,
                   help='分段秒数,0=按显存自动(默认);仅超分生效')
    p.add_argument('--trim', type=int, default=0, help='试跑帧数(0=全部,默认)')
    p.add_argument('--enc', choices=['gpu', 'cpu'], default='gpu', help='输出编码(默认 gpu)')
    p.add_argument('--out', default='', help='输出目录(默认=各输入文件所在目录)')
    p.add_argument('--shutdown', action='store_true', help='全部完成后 60 秒自动关机')
    p.add_argument('--check', action='store_true', help='仅检测引擎环境(文本输出)')
    p.add_argument('--json', action='store_true', help='结果以 JSON 输出(便于程序/AI 解析)')
    a = p.parse_args(argv)

    def 输出json(obj):
        print(json.dumps(obj, ensure_ascii=False, indent=2))

    def 报错(文本, code=2):
        if a.json:
            输出json({'ok': False, 'error': 文本})
        else:
            print('错误: ' + 文本, file=sys.stderr)
        return code

    if a.check:
        st = engine_status()
        结果 = {**st, 'ok': st['ok']}
        if a.json:
            输出json(结果)
        else:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0 if st['ok'] else 1

    st = engine_status()
    if not st['ok']:
        return 报错('引擎不完整: ' + '; '.join(st['errors']))

    # 收集输入(文件或目录)
    files = []
    for x in a.inputs:
        if os.path.isdir(x):
            files += sorted(str(f) for f in Path(x).iterdir()
                            if f.is_file() and f.suffix.lower() in CLI_视频后缀)
        elif os.path.isfile(x):
            files.append(os.path.normpath(x))
        else:
            return 报错(f'输入不存在: {x}')
    if not files:
        p.print_help()
        return 2

    run_mode = RUN_DAILY if a.run_mode == 'daily' else RUN_FULL
    gpu_sel = a.gpu if a.gpu == 'auto' else int(a.gpu)
    vram_eff = run_budget_gb(run_mode, a.vram, gpu_sel)
    scale_eff = 2.0 if a.scale is None else a.scale
    resolution = a.resolution
    # 自动调优要看输出面积:探测首个文件算一次(失败就退回按显存档位)
    out_mpx = None
    if a.mode in ('upscale', 'chain'):
        try:
            i0 = probe_video(files[0])
            if resolution:
                sc0, *_ = resolution_scale(resolution, i0['width'], i0['height'])
            else:
                sc0 = scale_eff
            ow0 = round(i0['width'] * sc0 / 2) * 2
            oh0 = round(i0['height'] * sc0 / 2) * 2
            out_mpx = ow0 * oh0 / 1e6
        except Exception:
            out_mpx = None
    tune = tune_settings({'auto': TUNE_PRESETS[0], 'native': TUNE_PRESETS[1],
                          'conservative': TUNE_PRESETS[2]}[a.tune],
                         None, gpu_sel, vram_eff, out_mpx)
    params = {
        'mode': a.mode,
        'run_mode': run_mode,
        'input': files[0],
        'inputs': files,
        'trim_frames': a.trim,
        'seg_seconds': 0 if a.mode == 'fi' else a.seg,
        '_tune_cli': a.tune,
        'upscale': {'model': a.model, 'scale': scale_eff,
                    'resolution': resolution,
                    'fps': int(round(a.fps_in or 24)), 'strength': a.strength,
                    'vram': vram_eff, 'vram_set': a.vram,
                    'enc': a.enc, 'gpu': a.gpu, 'tune': tune,
                    'fast_vae': {'enabled': bool(a.fast_vae),
                                 'mode': a.fast_vae_mode,
                                 'desoft_on': a.fast_vae_desoft > 0,
                                 'desoft': a.fast_vae_desoft,
                                 'sigma': a.fast_vae_desoft_sigma,
                                 'thresh': a.fast_vae_desoft_thresh,
                                 'no_offload': bool(a.vae_no_offload)}},
        'fi': {'model': a.fi_model, 'fps_in': a.fps_in or 0, 'fps_out': a.fps_out,
               'slowmo': 1.0, 'instances': 2, 'vram': 0.85,
               'rdt_on': True, 'rdt_sens': 5, 'scene': False,
               'enc': a.enc, 'gpu': a.gpu},
        'out': {'dir': a.out, 'prefix': '', 'date_sub': False,
                'keep_audio': True, 'shutdown': a.shutdown},
    }
    err = _validate(params)
    if err:
        return 报错(err)

    job = Job(params)
    threading.Thread(target=job_worker, args=(job,), daemon=True).start()

    已打印 = 0
    while job.status == 'running':
        logs = list(job.log)
        if not a.json:               # --json 模式静默,只输出最终 JSON
            for line in logs[已打印:]:
                print(line)
        已打印 = len(logs)
        time.sleep(0.4)
    if not a.json:
        for line in list(job.log)[已打印:]:
            print(line)

    结果 = [{'input': pth,
             'output': (e or '') if s == 'done' else '',
             'status': s, 'error': (e or '')[:300] if s != 'done' else ''}
            for pth, s, e in job.queue_done]
    if a.shutdown and job.status == 'done' and not job.cancelled:
        subprocess.run(['shutdown', '/s', '/t', '60', '/c', 'Topaz星光CLI: 全部完成'],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        print('已计划 60 秒后自动关机(shutdown /a 可取消)')

    if a.json:
        输出json({'ok': job.status == 'done' and not any(
                      s == 'failed' for _, s, *_ in job.queue_done),
                  'elapsed': job.elapsed(),
                  'results': 结果})
    else:
        print('=== 汇总 ===')
        for r in 结果:
            print(('OUTPUT: ' + r['output']) if r['output'] else
                  (f'FAILED: {r["input"]}' + (f' — {r["error"]}' if r['error'] else '')))
        print(f'用时 {job.elapsed()}s')
    return 0 if job.status == 'done' and not any(s == 'failed' for _, s, *_ in job.queue_done) else 3


def main():
    argv = sys.argv[1:]
    # 控制台版 CLI exe(文件名含 CLI):永远走命令行模式(无参数=帮助)
    if getattr(sys, 'frozen', False) and 'cli' in Path(sys.executable).stem.lower():
        return cli_main(argv)
    # 源码/GUI exe 带参数(文件/目录/选项)时也走命令行;无参数=GUI
    if argv and (argv[0] == '--cli' or os.path.exists(argv[0])
                 or argv[0].startswith('-')):
        return cli_main(argv)

    if '--check' in argv:
        st = engine_status()
        lines = [f'引擎: {"OK" if st["ok"] else "不完整"}']
        lines += ['安装目录: ' + str(st['install'] or '未找到'),
                  'ffmpeg: ' + str(st['ffmpeg'] or '未找到'),
                  '模型库: ' + str(st['model_store'] or '未找到'),
                  'slp26 权重: ' + ('✓' if st['slp26_ready'] else '✗'),
                  'Fast VAE 引擎模块(slf3): ' + ('✓' if st['fast_vae_engine'] else '✗(需引擎 20261208.0+)'),
                  'Fast VAE 注入组件: ' + ('✓' if st['fast_vae_component'] else '✗'),
                  '模型元数据: ' + str(st['model_meta'] or '未找到'),
                  'GPU: ' + (', '.join(f"#{g['driver_idx']} {g['name']}" for g in st['gpus']) or '未检测到')]
        tc = get_tune_cache()
        if tc is None:
            lines.append('调优注入: 未验证(启动程序后点「测试注入」,或首次带调优任务自动验证)')
        elif tc.get('ok'):
            lines.append(f"调优注入: ✓ 已生效({tc.get('module', '?')},{tc.get('checked_at', '')})")
        else:
            lines.append('调优注入: ✗ 未生效(按原生运行)')
        lines.append('slptune 组件: ' + ('✓' if (SLPTUNE_DIR / 'sitecustomize.py').is_file() else '✗ 缺失'))
        lines += st['errors']
        try:
            print('\n'.join(lines))
        except Exception:
            pass
        r = tk.Tk(); r.withdraw()
        messagebox.showinfo('Topaz 星光独立UI — 引擎检测', '\n'.join(lines))
        return 0 if st['ok'] else 1

    st = engine_status()
    root = tk.Tk()
    try:
        dpi = root.winfo_fpixels('1i')
        if dpi > 96:
            root.tk.call('tk', 'scaling', dpi / 72.0)
    except Exception:
        pass
    try:
        App(root)
    except Exception:
        import traceback
        err = traceback.format_exc()
        try:
            (APP_DIR / 'topaz_ui_error.log').write_text(err, encoding='utf-8')
            messagebox.showerror('启动失败', err[-1500:])
        except Exception:
            pass
        raise
    print('Topaz Starlight UI | 引擎: ' + ('OK' if st['ok'] else '; '.join(st['errors'])))
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
