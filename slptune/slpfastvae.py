# -*- coding: utf-8 -*-
"""Starlight 2.6 + Starlight Fast 3 轻量 VAE 混合模式注入钩子。

由同目录的 sitecustomize.py 通过 PYTHONPATH 导入(不向 Topaz 引擎目录写 .pth)。
仅在 Fast VAE 相关环境变量存在时安装钩子;未启用时不安装任何钩子,不影响原生运行。

原理:
  slp-26 与 slf-3 共用同一套 DiT 权重与 latent 空间(16 通道,8x 空间 / 4x 时间),
  但 slp-26 的 VAE 是 250.6M 参数 bf16 标准版,slf-3 是 127.1M 参数 fp16 蒸馏版。
  本钩子在 slp-25 runner 的 `_ensure_vae_decoder` 完成后,用 slf-3 的 runner 构建出
  蒸馏版 VAE 并替换 `runner.vae`,同时对 dtype(bf16<->fp16)和 progress_fn 做适配。
  失败安全:任何异常只打日志,保留原生 slp-26 VAE 继续运行。
"""
import gc
import os
import sys
import traceback

_TAG = '[fast-vae] '


def _log(msg):
    try:
        print(_TAG + str(msg), file=sys.stderr, flush=True)
    except Exception:
        pass


def _desoft_params():
    """Fast 解码器细节柔化参数(负向 unsharp + 可选 coring);未开启或非法返回 None。"""
    try:
        amt = float(os.environ.get('SLPTUNE_FAST_VAE_DESOFT', '0') or 0)
        sigma = float(os.environ.get('SLPTUNE_FAST_VAE_DESOFT_SIGMA', '1.2') or 1.2)
        thresh = float(os.environ.get('SLPTUNE_FAST_VAE_DESOFT_THRESH', '0') or 0)
    except (TypeError, ValueError):
        return None
    if amt <= 0:
        return None
    return (min(1.0, amt), max(0.3, min(6.0, sigma)), max(0.0, thresh))


def _slf3_patch_needed():
    """直出 slf-3 是否需要挂钩子(解码柔化 / 大显存禁 offload)。"""
    return _desoft_params() is not None \
        or os.environ.get('SLPTUNE_VAE_NO_OFFLOAD') == '1'


_desoft_logged = False


def _soften_tensor(x, torch):
    """对 Fast 解码器输出做细节柔化: out = out - w * (out - blur(out))。
    thresh > 0 时按当前块平均细节幅值归一化: T = thresh * mean(|detail|),
    w = amt * exp(-(|detail|/T)^2),小幅值微纹理按 amt 衰减,大幅值边缘权重趋 0;
    thresh = 0 时退化为等比例负向 unsharp(w = amt)。
    sigma 以 1080p 为基准按画面短边缩放;逐帧 2D 可分离高斯,避免时间串帧。"""
    global _desoft_logged
    cfg = _desoft_params()
    if cfg is None or not isinstance(x, torch.Tensor) \
            or x.dim() not in (4, 5) or not x.is_floating_point():
        return x
    amt, sigma_ref, thresh = cfg
    orig_dim = x.dim()
    perm = False
    cthw = False
    if orig_dim == 5:
        if x.shape[1] == 3:
            pass
        elif x.shape[2] == 3:          # [B,T,C,H,W] -> [B,C,T,H,W]
            x = x.permute(0, 2, 1, 3, 4)
            perm = True
        else:
            if not _desoft_logged:
                _log('柔化跳过: 无法识别的 5D 张量 shape=%s' % (tuple(x.shape),))
            return x
    elif x.shape[1] == 3:
        pass                           # [B,C,H,W]
    elif x.shape[0] == 3:
        cthw = True                    # [C,T,H,W](slf-3 runner.vae_decode 输出)
    else:
        if not _desoft_logged:
            _log('柔化跳过: 无法识别的 4D 张量 shape=%s' % (tuple(x.shape),))
        return x
    try:
        import torch.nn.functional as F
        if cthw:
            b = 1
            c, t = x.shape[0], x.shape[1]
        else:
            b, c = x.shape[0], x.shape[1]
            t = x.shape[2] if orig_dim == 5 else 1
        h, w = x.shape[-2], x.shape[-1]
        n = b * c * t
        y = x.reshape(n, 1, h, w)
        scale = max(0.5, min(4.0, min(h, w) / 1080.0))
        sigma = max(0.3, sigma_ref * scale)
        radius = max(1, min(int(round(3.0 * sigma)), max(1, (min(h, w) - 1) // 2)))
        xs = torch.arange(-radius, radius + 1, device=y.device, dtype=torch.float32)
        k = torch.exp(-(xs * xs) / (2.0 * sigma * sigma))
        k = k / k.sum()
        kh = k.view(1, 1, -1, 1)
        kw = k.view(1, 1, 1, -1)
        # 分块处理: 整段解码结果可能超过 conv2d 的 int32 索引上限,且一次性转
        # float32 会让显存翻倍;按块转换/滤波/回写,块内峰值元素数控制在 2^25 内。
        chunk = max(1, min(n, (1 << 25) // max(1, h * w)))
        out = torch.empty_like(y)
        for i in range(0, n, chunk):
            yc = y[i:i + chunk].float()
            blur = F.conv2d(F.pad(yc, (0, 0, radius, radius), mode='reflect'), kh)
            blur = F.conv2d(F.pad(blur, (radius, radius, 0, 0), mode='reflect'), kw)
            detail = yc - blur
            dscale = detail.abs().mean().item()
            if thresh > 0 and dscale > 1e-12:
                # 阈值按当前块平均细节幅值归一化(相对阈值):1.0≈覆盖平均幅值以下,
                # 越大覆盖越多;平滑高斯权重避免绝对阈值过小直接失效
                teff = thresh * dscale
                wgt = (detail / teff).pow_(2).neg_().exp_().mul_(amt)
            else:
                teff = 0.0
                wgt = amt
            if not _desoft_logged:
                _desoft_logged = True
                try:
                    _log('柔化输入: shape=%s dtype=%s range=[%.4f, %.4f] amt=%.2f '
                         'sigma=%.2f(基准%.2f) thresh=%.2f 平均细节=%.4f 有效阈值=%.4f'
                         % (tuple(x.shape), x.dtype, float(x.amin()), float(x.amax()),
                            amt, sigma, sigma_ref, thresh, dscale, teff))
                except Exception:
                    pass
            vmin, vmax = yc.amin().item(), yc.amax().item()
            out[i:i + chunk] = (yc - wgt * detail).clamp_(min=vmin, max=vmax).to(y.dtype)
        if orig_dim == 5:
            out = out.reshape(b, c, t, h, w)
            if perm:
                out = out.permute(0, 2, 1, 3, 4)
        elif cthw:
            out = out.reshape(c, t, h, w)
        else:
            out = out.reshape(b, c, h, w)
        return out
    except Exception as e:
        _log('细节柔化失败(已忽略): ' + repr(e))
        return x


def _soften_result(res, torch):
    if isinstance(res, torch.Tensor):
        return _soften_tensor(res, torch)
    if isinstance(res, (list, tuple)):
        vals = [_soften_tensor(v, torch) if isinstance(v, torch.Tensor) else v
                for v in res]
        try:
            return type(res)(vals) if isinstance(res, list) else type(res)(*vals)
        except Exception:
            return res
    return res


def _unwrap_soften(fn):
    """若 fn 是柔化包装器,返回其原始函数,避免二次包装导致重复柔化。"""
    while getattr(fn, '_fastvae_desoft_wrap', False):
        fn = fn._fastvae_orig
    return fn


def _wrap_native_decode_soften(vae, attr='decode'):
    """给未走 Fast VAE 适配器的解码器(原生 slp-26 / 直出 slf-3)挂解码柔化。
    已由 Fast VAE 适配器带柔化的 decode 会被跳过。"""
    if _desoft_params() is None:
        return False
    fn = getattr(vae, attr, None)
    if fn is None or getattr(fn, '_fastvae_desoft', False) \
            or getattr(fn, '_fastvae_desoft_wrap', False):
        return False
    try:
        import torch

        def wrapper(*a, **k):
            return _soften_result(fn(*a, **k), torch)
        wrapper._fastvae_desoft_wrap = True
        wrapper._fastvae_orig = fn
        setattr(vae, attr, wrapper)
    except Exception as e:
        _log('挂载解码柔化失败(已忽略): ' + repr(e))
        return False
    amt, sigma, thresh = _desoft_params()
    _log('解码柔化已启用(%s): 细节衰减=%.2f 半径σ=%.2f 微纹理阈值=%.3f'
         % (attr, amt, sigma, thresh))
    return True


if os.environ.get('SLPTUNE_FAST_VAE') == '1' \
        or os.environ.get('SLPTUNE_FAST_VAE_DESOFT') \
        or os.environ.get('SLPTUNE_FAST_VAE_DESOFT_SIGMA') \
        or os.environ.get('SLPTUNE_FAST_VAE_DESOFT_THRESH') \
        or os.environ.get('SLPTUNE_VAE_NO_OFFLOAD') == '1' \
        or os.environ.get('SLPTUNE_VAE_NO_TILE') == '1' \
        or os.environ.get('SLPTUNE_VAE_ENC_TILE') \
        or os.environ.get('SLPTUNE_VAE_DEC_TILE') \
        or os.environ.get('SLPTUNE_VAE_ENC_OVERLAP') \
        or os.environ.get('SLPTUNE_VAE_DEC_OVERLAP') \
        or os.environ.get('SLPTUNE_HWDEC') == '1' \
        or os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
    import importlib
    import importlib._bootstrap as _ib

    _patched = set()
    _slf3_patched = set()

    def _find_slf3_runner_cls():
        """找到 slf-3 的 runner 子类(带 _ensure_vae_decoder 与 _m_0lemsxn58yzc)。"""
        for mn in ('models.slf3.efaitgnrl5ce', 'models.slf3.yj9wy8qxa1f5'):
            try:
                m = importlib.import_module(mn)
            except Exception:
                continue
            cands = []
            for n in dir(m):
                try:
                    obj = getattr(m, n)
                except Exception:
                    continue
                if isinstance(obj, type) and hasattr(obj, '_ensure_vae_decoder') \
                        and hasattr(obj, '_m_0lemsxn58yzc'):
                    cands.append(obj)
            # 优先取子类(带 _m_bfu7mlqi9lxh 等具体模型方法)
            for obj in cands:
                if hasattr(obj, '_m_bfu7mlqi9lxh'):
                    return obj
            if cands:
                return cands[0]
        return None

    def _cast_args(args, torch, device=None):
        dtype = None
        out = []
        for x in args:
            if isinstance(x, torch.Tensor) and x.is_floating_point():
                if dtype is None:
                    dtype = x.dtype
                if device is not None:
                    out.append(x.to(device=device, dtype=torch.float16))
                else:
                    out.append(x.to(dtype=torch.float16))
            else:
                out.append(x)
        return out, dtype

    def _cast_result(res, dtype, torch):
        if dtype is None:
            return res
        if isinstance(res, torch.Tensor):
            return res.to(dtype=dtype)
        if isinstance(res, tuple) and hasattr(res, '_fields'):
            vals = []
            for v in res:
                if isinstance(v, torch.Tensor):
                    vals.append(v.to(dtype=dtype))
                else:
                    try:
                        if hasattr(v, 'mean'):
                            v.mean = v.mean.to(dtype=dtype)
                        if hasattr(v, 'logvar'):
                            v.logvar = v.logvar.to(dtype=dtype)
                    except Exception:
                        pass
                    vals.append(v)
            try:
                return type(res)(*vals)
            except Exception:
                return res
        return res

    def _install_adapters(vae, torch, device=None):
        """让 slf-3 的 fp16 VAE 兼容 slp-25 管线的 bf16 输入与 progress_fn 参数。"""
        if device is None:
            try:
                p = next(iter(vae.parameters()))
                device = p.device if p.device.type == 'cuda' else torch.device('cuda', 0)
            except Exception:
                device = torch.device('cuda', 0)
        for fn_name in ('preprocess', 'encode', 'decode', 'postprocess'):
            orig = getattr(vae, fn_name, None)
            if orig is None:
                continue
            orig = _unwrap_soften(orig)

            def make(fn, fn_name=fn_name):
                def wrapper(*a, **k):
                    k.pop('progress_fn', None)
                    args, dtype = _cast_args(a, torch, device)
                    res = fn(*args, **k)
                    if fn_name == 'decode':
                        res = _soften_result(res, torch)
                    return _cast_result(res, dtype, torch)
                if fn_name == 'decode':
                    wrapper._fastvae_desoft = True
                return wrapper
            try:
                setattr(vae, fn_name, make(orig))
            except Exception as e:
                _log(f'适配 {fn_name} 失败: {e!r}')

    def _swap_to_fast_vae(rs):
        import torch
        old = getattr(getattr(rs, 'runner', None), 'vae', None)
        if old is None:
            _log('未找到 slp-25 VAE,跳过混合模式')
            return
        mode = os.environ.get('SLPTUNE_FAST_VAE_MODE', 'both').strip().lower()
        if mode not in ('both', 'encoder', 'decoder'):
            mode = 'both'
        outer_cls = _find_slf3_runner_cls()
        if outer_cls is None:
            _log('当前引擎未找到 slf-3 模型模块,回退原生 VAE')
            return
        outer = None
        try:
            outer = outer_cls(
                name='slf3-win-nvidia-1gpu', serve_name='slf-3',
                module='slf3.efaitgnrl5ce', platform='windows',
                gpu_from='nvidia', multigpu=False, no_input_image=False,
                model_paths=['data/slp26'], gpu_id='0', gpu_ids=[0],
                max_gpu_mem=96.0, max_gpu_ram=96.0, device='cuda:0')
            # 仅借它构建 Fast VAE,临时 runner 不需要再挂柔化
            try:
                outer._fastvae_extract_only = True
            except Exception:
                pass
            # 确保与 slp-25 使用同一个模型目录(slp26)
            try:
                md = getattr(rs, 'model_dir', None)
                if md:
                    outer.model_dir = str(md)
            except Exception:
                pass
            outer._m_0lemsxn58yzc()
            outer._ensure_vae_decoder()
            vae3 = getattr(getattr(outer, 'runner', None), 'vae', None)
            if vae3 is None:
                raise RuntimeError('slf-3 VAE 构建失败')
            # slf-3 VAE 默认可能在 CPU(由外层的 offload 逻辑管理),这里显式放到 GPU
            try:
                old_dev = next(iter(old.parameters())).device
            except Exception:
                old_dev = None
            dev = old_dev if (old_dev is not None and old_dev.type == 'cuda') \
                else torch.device('cuda', 0)
            try:
                vae3 = vae3.to(device=dev)
                vae3.eval()
            except Exception as e:
                _log('移动 slf-3 VAE 到 GPU 失败: ' + repr(e))
            if mode == 'both':
                _install_adapters(vae3, torch, dev)
                rs.runner.vae = vae3
                _log('已启用混合模式: slp-26 采样 + Fast 3 轻量 VAE (编码+解码)')
            else:
                fn_name = 'encode' if mode == 'encoder' else 'decode'
                orig = _unwrap_soften(getattr(vae3, fn_name))

                def delegate(*a, **k):
                    if os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
                        try:
                            t0 = a[0] if a else None
                            p0 = next(iter(vae3.parameters()), None)
                            _log('delegate %s start arg0=%r dev=%r vae3_dev=%r kwargs=%s' % (
                                fn_name, getattr(t0, 'shape', None), getattr(t0, 'device', None),
                                getattr(p0, 'device', None), list(k.keys())))
                        except Exception:
                            pass
                    k.pop('progress_fn', None)
                    args, dtype = _cast_args(a, torch, dev)
                    res = orig(*args, **k)
                    if fn_name == 'decode':
                        res = _soften_result(res, torch)
                    if os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
                        _log('delegate %s done' % fn_name)
                    return _cast_result(res, dtype, torch)
                if fn_name == 'decode':
                    delegate._fastvae_desoft = True
                setattr(old, fn_name, delegate)
                if mode == 'encoder':
                    _log('已启用混合模式(仅编码器): 编码用 Fast 3,解码用原生 slp-26 解码器')
                else:
                    _log('已启用混合模式(仅解码器): 固定使用 Fast 3 解码器(偏锐度高)')
            if mode in ('both', 'decoder') and _desoft_params() is not None:
                amt, sigma, thresh = _desoft_params()
                _log('解码柔化已启用(Fast 解码器): 细节衰减=%.2f 半径σ=%.2f 微纹理阈值=%.3f'
                     % (amt, sigma, thresh))
        finally:
            # 释放临时构建的 slf-3 DiT/runner,只保留 vae3
            if outer is not None:
                try:
                    if getattr(outer, 'runner', None) is not None:
                        outer.runner.dit = None
                        outer.runner = None
                except Exception:
                    pass
                try:
                    del outer
                    gc.collect()
                    torch.cuda.empty_cache()
                except Exception:
                    pass

    def _apply_vae_options(rs):
        """高显存可选:关闭 VAE 分块(tiled=False)以降低 CPU 调度/搬运开销;调试日志。"""
        vae = getattr(getattr(rs, 'runner', None), 'vae', None)
        if vae is None:
            return
        # 解码柔化:Fast VAE 适配器已带柔化的会跳过,这里覆盖原生解码器与仅编码器模式
        if _desoft_params() is not None:
            _wrap_native_decode_soften(vae)
        if os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
            _log('VAE options: type=%s tensor_offload_device=%r use_tiling=%r '
                 'use_slicing=%r tile_sample=%r tile_latent=%r' % (
                     type(vae).__name__,
                     getattr(vae, 'tensor_offload_device', None),
                     getattr(vae, 'use_tiling', None),
                     getattr(vae, 'use_slicing', None),
                     getattr(vae, 'tile_sample_min_size', None),
                     getattr(vae, 'tile_latent_min_size', None)))
        if os.environ.get('SLPTUNE_VAE_NO_OFFLOAD') == '1':
            try:
                import torch
                dev = torch.device('cuda', 0)
                if hasattr(vae, 'tensor_offload_device'):
                    vae.tensor_offload_device = dev
                ctx = getattr(rs, 'ctx', None)
                if isinstance(ctx, dict):
                    ctx['vae_offload_device'] = dev
                    ctx['tensor_offload_device'] = dev
                _log('已禁止 VAE/中间张量 offload 到 CPU(改为 cuda:0)')
            except Exception as e:
                _log('设置 VAE offload 失败: ' + repr(e))
        if os.environ.get('SLPTUNE_VAE_NO_SLICING') == '1':
            try:
                fn = getattr(vae, 'set_causal_slicing', None)
                if fn is not None:
                    fn(split_size=None, memory_device='same')
                    _log('已尝试关闭 causal slicing (split_size=None)')
            except Exception as e:
                _log('关闭 causal slicing 失败: ' + repr(e))
        # 可选的 VAE tile 大小 / 重叠覆盖(仅大显存实验用)
        for fn_name, tile_env, ov_env in (
                ('encode', os.environ.get('SLPTUNE_VAE_ENC_TILE'),
                 os.environ.get('SLPTUNE_VAE_ENC_OVERLAP')),
                ('decode', os.environ.get('SLPTUNE_VAE_DEC_TILE'),
                 os.environ.get('SLPTUNE_VAE_DEC_OVERLAP'))):
            if not tile_env and not ov_env:
                continue
            fn = getattr(vae, fn_name, None)
            if fn is None or getattr(fn, '_fastvae_tile', False):
                continue

            def make_tile(orig, tile_env=tile_env, ov_env=ov_env):
                def wrapper(*a, **k):
                    try:
                        if tile_env:
                            t = int(float(tile_env))
                            k['tile_size'] = (t, t)
                        if ov_env:
                            o = int(float(ov_env))
                            k['tile_overlap'] = (o, o)
                    except Exception:
                        pass
                    return orig(*a, **k)
                wrapper._fastvae_tile = True
                return wrapper
            try:
                setattr(vae, fn_name, make_tile(fn))
                _log(f'VAE {fn_name} tile 覆盖: size={tile_env} overlap={ov_env}')
            except Exception as e:
                _log(f'设置 VAE {fn_name} tile 失败: {e!r}')
        if os.environ.get('SLPTUNE_VAE_NO_TILE') != '1':
            return
        for fn_name in ('encode', 'decode'):
            fn = getattr(vae, fn_name, None)
            if fn is None or getattr(fn, '_fastvae_notile', False):
                continue

            def make(orig):
                def wrapper(*a, **k):
                    k['tiled'] = False
                    k.pop('tile_size', None)
                    k.pop('tile_overlap', None)
                    return orig(*a, **k)
                wrapper._fastvae_notile = True
                return wrapper
            try:
                setattr(vae, fn_name, make(fn))
            except Exception as e:
                _log(f'关闭 VAE 分块失败({fn_name}): {e!r}')
        _log('已关闭 VAE 分块(tiled=False)')

    def _patch_module(name, mod):
        if name in _patched:
            return
        for n in dir(mod):
            try:
                obj = getattr(mod, n)
            except Exception:
                continue
            if isinstance(obj, type) and hasattr(obj, '_ensure_vae_decoder') \
                    and hasattr(obj, '_m_cs6qfrs3tc98'):
                orig = obj._ensure_vae_decoder
                if getattr(orig, '_fastvae_wrapped', False):
                    continue

                def wrapper(self, *a, **k):
                    r = orig(self, *a, **k)
                    if os.environ.get('SLPTUNE_FAST_VAE') == '1':
                        try:
                            _swap_to_fast_vae(self)
                        except Exception as e:
                            _log('混合模式切换失败,回退原生 VAE: ' + repr(e))
                            _log(traceback.format_exc()[:800])
                    try:
                        _apply_vae_options(self)
                    except Exception as e:
                        _log('VAE 选项应用失败: ' + repr(e))
                    return r
                wrapper._fastvae_wrapped = True
                try:
                    obj._ensure_vae_decoder = wrapper
                except Exception as e:
                    _log(f'挂载 runner 钩子失败: {e!r}')
                else:
                    _patched.add(name)
                    _log(f'已挂载 slp-25 runner 钩子 ({name}.{n})')
                    return

    def _apply_slf3_ctx(outer_obj):
        """大显存: 同步更新外层 ctx 的 offload 设备(引擎据此搬移 VAE/中间张量)。"""
        if os.environ.get('SLPTUNE_VAE_NO_OFFLOAD') != '1' or outer_obj is None:
            return
        ctx = getattr(outer_obj, 'ctx', None)
        if not isinstance(ctx, dict):
            return
        try:
            import torch
            dev = torch.device('cuda', 0)
            ctx['vae_offload_device'] = dev
            ctx['tensor_offload_device'] = dev
        except Exception as e:
            _log('slf-3 设置 ctx offload 失败: ' + repr(e))

    def _apply_slf3_options(run_obj, vae, verbose=True):
        """大显存: 禁止 slf-3 runner / VAE 的 offload 到 CPU。"""
        if run_obj is None or os.environ.get('SLPTUNE_VAE_NO_OFFLOAD') != '1':
            return
        try:
            import torch
            dev = torch.device('cuda', 0)
            for attr in ('_vae_offload_device', '_tensor_offload_device'):
                if hasattr(run_obj, attr):
                    setattr(run_obj, attr, dev)
            if vae is not None and hasattr(vae, 'tensor_offload_device'):
                vae.tensor_offload_device = dev
            if verbose:
                _log('slf-3: 已禁止 VAE/中间张量 offload 到 CPU(改为 cuda:0)')
        except Exception as e:
            _log('slf-3 设置 offload 失败: ' + repr(e))

    def _patch_slf3_module(name, mod):
        """给直出 slf-3 的 runner 挂解码柔化 / 大显存选项(不替换其 VAE)。
        注意: 该引擎 slf-3 的 vae_decode 闭包内部分块参数是固定的,外部注入不生效,
        所以 VAE 分块覆盖仅对 slp-26 开放。"""
        if name in _slf3_patched:
            return
        for n in dir(mod):
            try:
                obj = getattr(mod, n)
            except Exception:
                continue
            if not (isinstance(obj, type) and hasattr(obj, '_ensure_vae_decoder')
                    and hasattr(obj, '_m_0lemsxn58yzc')):
                continue
            orig = obj._ensure_vae_decoder
            if getattr(orig, '_fastvae_wrapped', False):
                continue

            orig_init = getattr(obj, '_m_0lemsxn58yzc', None)
            if orig_init is not None and not getattr(orig_init, '_fastvae_wrapped', False):
                def init_wrapper(self, *a, **k):
                    if not getattr(self, '_fastvae_extract_only', False):
                        try:
                            pre_run = getattr(self, 'runner', None)
                            _apply_slf3_options(pre_run, getattr(pre_run, 'vae', None), False)
                            _apply_slf3_ctx(self)
                        except Exception as e:
                            _log('slf-3 选项预挂载失败(已忽略): ' + repr(e))
                    return orig_init(self, *a, **k)
                init_wrapper._fastvae_wrapped = True
                try:
                    obj._m_0lemsxn58yzc = init_wrapper
                except Exception as e:
                    _log('挂载 slf-3 build 钩子失败: ' + repr(e))

            def wrapper(self, *a, **k):
                if not getattr(self, '_fastvae_extract_only', False):
                    try:
                        pre_run = getattr(self, 'runner', None)
                        _apply_slf3_options(pre_run, getattr(pre_run, 'vae', None), False)
                        _apply_slf3_ctx(self)
                    except Exception as e:
                        _log('slf-3 选项预挂载失败(已忽略): ' + repr(e))
                r = orig(self, *a, **k)
                if getattr(self, '_fastvae_extract_only', False):
                    return r
                try:
                    run_obj = getattr(self, 'runner', None)
                    vae = getattr(run_obj, 'vae', None)
                    if _desoft_params() is not None:
                        if vae is not None:
                            _wrap_native_decode_soften(vae)
                        if run_obj is not None:
                            # slf-3 实际解码走 runner.vae_decode(内部用 tiled/compiled 解码)
                            _wrap_native_decode_soften(run_obj, 'vae_decode')
                    _apply_slf3_options(run_obj, vae)
                    _apply_slf3_ctx(self)
                except Exception as e:
                    _log('slf-3 选项挂载失败(已忽略): ' + repr(e))
                return r
            wrapper._fastvae_wrapped = True
            try:
                obj._ensure_vae_decoder = wrapper
            except Exception as e:
                _log(f'挂载 slf-3 runner 钩子失败: {e!r}')
            else:
                _slf3_patched.add(name)
                _log(f'已挂载 slf-3 runner 钩子 ({name}.{n})')
                return

    def _patch_av(mod):
        if getattr(mod, '_fastvae_av_patched', False):
            return
        orig_open = getattr(mod, 'open', None)
        if orig_open is None:
            return

        def open_hook(*a, **k):
            if os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
                _log(f'av.open args={a!r} kwargs={k!r}'[:600])
            hw_requested = False
            if os.environ.get('SLPTUNE_HWDEC') == '1' and 'hwaccel' not in k:
                try:
                    from av.codec.hwaccel import HWAccel
                    k['hwaccel'] = HWAccel('cuda', allow_software_fallback=True)
                    hw_requested = True
                except Exception as e:
                    _log('HWAccel 初始化失败: ' + repr(e))
            c = orig_open(*a, **k)
            if os.environ.get('SLPTUNE_VAE_DEBUG') == '1':
                try:
                    for st in c.streams.video:
                        cc = st.codec_context
                        _log('video stream codec=%s is_hwaccel=%r pix_fmt=%r' % (
                            getattr(cc, 'name', '?'), getattr(cc, 'is_hwaccel', '?'),
                            getattr(st, 'format', None)))
                except Exception as e:
                    _log('stream debug err: ' + repr(e))
            return c
        mod.open = open_hook
        mod._fastvae_av_patched = True
        _log('已挂钩 av.open (HWDEC=%s)' % os.environ.get('SLPTUNE_HWDEC'))

    try:
        _orig_find = _ib._find_and_load

        def _find_and_load_hook(name, import_):
            m = _orig_find(name, import_)
            try:
                if name == 'av' or name.startswith('av.'):
                    if 'av' in sys.modules:
                        _patch_av(sys.modules['av'])
                if name.startswith('models.slp25') and name not in _patched:
                    _patch_module(name, m)
                if _slf3_patch_needed() \
                        and name.startswith('models.slf3') and name not in _slf3_patched:
                    _patch_slf3_module(name, m)
            except Exception as e:
                _log('import hook err: ' + repr(e))
            return m

        _ib._find_and_load = _find_and_load_hook
        # 已加载的 slp25 / slf3 模块也补一次
        for mn in list(sys.modules):
            if mn.startswith('models.slp25') and mn not in _patched:
                try:
                    _patch_module(mn, sys.modules[mn])
                except Exception:
                    pass
            elif _slf3_patch_needed() \
                    and mn.startswith('models.slf3') and mn not in _slf3_patched:
                try:
                    _patch_slf3_module(mn, sys.modules[mn])
                except Exception:
                    pass
    except Exception as e:
        _log('安装 import 钩子失败: ' + repr(e))
