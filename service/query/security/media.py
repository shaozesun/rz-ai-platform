"""安防 L2 媒体：监控点抓拍 → 会话产物（仿 browser 截图的原子发布）。

取图口径：先按监控点取流地址（rtsp 优先、hls 兜底），再用后端进程的 ffmpeg
抓一帧落盘成 jpg。**字节不进工具上下文** —— 只返回 `artifacts[{name,url,size}]`，
由模型输出 `<file url name/>` 交付。

产物目录与 URL 段与 browser 同构，只是在会话目录下的 `security/` 子目录、文件名为
纯 ASCII（中文监控点名会被清洗掉，改由模型在 `<file name/>` 里写可读名）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from service.query.security import endpoints, http
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_GRAB_TIMEOUT = 30.0
_FFMPEG = 'ffmpeg'
_SLUG_RE = re.compile(r'[^0-9A-Za-z_-]+')


def _slug(name: str) -> str:
  """把监控点名清洗成 ASCII 片段（中文名会变空 → 回退 camera）。"""
  text = _SLUG_RE.sub('', name or '')[:40]
  return text or 'camera'


async def _resolve_preview(inst, camera_id, protocol: str) -> str:
  """取某协议的取流地址（rtsp/hls）。"""
  body = {
    'cameraIndexCode': camera_id,
    'streamType': 0,
    'protocol': protocol,
    'transmode': 1,
    'expand': 'streamform=rtp',
  }
  data = await http.post(inst, endpoints.PREVIEW_PATH, body)
  url = data.get('url') or data.get('data') or ''
  if not url:
    raise SecurityError(f'取流接口未返回 {protocol} 地址（监控点可能离线/未授权）')
  return str(url)


async def _grab_frame(url: str) -> bytes:
  """ffmpeg 从流里抓一帧 → jpg 字节。"""
  scheme = url.split(':', 1)[0].lower()
  with tempfile.TemporaryDirectory() as tmpdir:
    out = Path(tmpdir) / 'frame.jpg'
    args = [_FFMPEG, '-hide_banner', '-loglevel', 'error', '-y']
    if scheme == 'rtsp':
      args += ['-rtsp_transport', 'tcp']
    args += ['-i', url, '-frames:v', '1', '-q:v', '2', '-update', '1', str(out)]
    try:
      proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
      )
    except FileNotFoundError as e:
      raise SecurityError('后端未安装 ffmpeg，无法抓拍（请检查镜像依赖）') from e
    try:
      _, err = await asyncio.wait_for(proc.communicate(), timeout=_GRAB_TIMEOUT)
    except asyncio.TimeoutError:
      proc.kill()
      await proc.wait()
      raise SecurityError(f'抓拍超时（>{int(_GRAB_TIMEOUT)}s，流不可达或编码不适配）')
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
      detail = err.decode('utf-8', 'ignore').strip()[-300:] or '未知错误'
      raise SecurityError(f'抓拍失败（ffmpeg）：{detail}')
    return out.read_bytes()


def _publish(camera_name: str, data: bytes) -> dict:
  """原子发布抓拍图到 {thread}/security/（绝不覆盖同名文件），返回产物描述。"""
  from core.agent.user_context import get_current_thread_id
  from core.sandbox import datasets as sandbox_datasets

  thread_id = get_current_thread_id() or 'default'
  out_dir = sandbox_datasets.thread_dir(thread_id) / 'security'
  out_dir.mkdir(parents=True, exist_ok=True)
  stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
  base = f'snap-{_slug(camera_name)}-{stamp}'
  for i in range(200):
    name = f'{base}.jpg' if i == 0 else f'{base}-{i}.jpg'
    final = out_dir / name
    tmp = out_dir / f'.{name}.{os.getpid()}-{i}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
      with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
      st_tmp = os.stat(tmp)
      try:
        os.link(tmp, final)
      except FileExistsError:
        continue
      st_final = os.stat(final)
      if (st_tmp.st_dev, st_tmp.st_ino) != (st_final.st_dev, st_final.st_ino):
        final.unlink(missing_ok=True)
        raise SecurityError('产物发布校验失败（inode 不一致）')
    finally:
      try:
        tmp.unlink(missing_ok=True)
      except OSError:
        pass
    url = f'/api/v1/chat/agent/artifacts/{quote(thread_id)}/security/{quote(name)}'
    return {'name': name, 'url': url, 'size': len(data)}
  raise SecurityError('产物文件名冲突过多，未保存')


async def capture(inst, camera_id, camera_name: str) -> tuple[bytes, dict]:
  """抓取监控点一张当前画面：返回 (jpg 字节, artifacts 描述)。"""
  errors: list[str] = []
  for protocol in ('rtsp', 'hls'):
    try:
      url = await _resolve_preview(inst, camera_id, protocol)
      raw = await _grab_frame(url)
    except SecurityError as e:
      errors.append(f'{protocol}: {e}')
      continue
    return raw, _publish(camera_name, raw)
  raise SecurityError('抓拍失败（已尝试 rtsp/hls）：' + '；'.join(errors))
