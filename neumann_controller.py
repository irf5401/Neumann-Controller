#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Neumann Controller

基于森海塞尔 SSC 协议的桌面控制工具：只用标准库，通过 mDNS / SSC 与音箱通信。
  * 发现：标准 mDNS/DNS-SD 查询 _ssc._tcp.local（IPv6 组播，全/指定网卡）
  * 读取：TCP 45，SSC JSON + CRLF，所有读取请求叶子一律为 null

写入能力（全部通过 SSC，且仅限白名单路径）：
  * Logo 亮度 /ui/logo/brightness：调整后即时生效；
  * 输出电平 / 延时 / 相位校正 / 输入反相 / 10 段 EQ（enabled/frequency/q/boost/gain）：
    点“写入此音箱 / 写入全部音箱”时写入 DSP；
  * 每次写入后调用 /device/save_settings 保存到设备，并回读校验；
  * 闪灯识别 /device/identify/logo（"SETUP" / ""）；
  * 读取仍只允许 null 叶子（assert_read_only）。
  * 写入前会自动备份当前快照到程序目录 backups/ 下。

用法：
  python neumann_controller.py            # 打开图形界面
  python neumann_controller.py --check    # 命令行自检：发现设备并打印 10 段 EQ
  python neumann_controller.py --check --ifindex 10
"""
import argparse
import json
import math
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

SERVICE = "_ssc._tcp.local"
READ_ONLY = True

# 界面上允许调节的范围（输出电平/增益按用户要求收紧；其余为设备实测可接受范围）
LIMITS = {
    "level": (54.0, 114.0),
    "delay": (0.0, 100.0),
    "frequency": (10.0, 24000.0),
    "q": (0.1, 16.0),
    "boost": (-20.0, 12.0),
    "logo": (0, 100),
    "standby_time": (1, 240),
    "standby_level": (-93, -63),
}
STANDBY_TIME_DEFAULT = 90
STANDBY_LEVEL_DEFAULT = -76
METER_FLOOR_DB = -100.0
METER_SPAN_DB = 100.0
# 电平表轮询间隔（秒）：与 KH-Control 一致，左右统一 1 Hz
METER_POLL_LEFT = 1.0
METER_POLL_RIGHT = 1.0

# ---------------------------------------------------------------- 输入电平 → 实际电压换算
# SSC /m/audio 读物为音箱校准后的输入电平（单位 dB）。
# 按 REW 信号发生器校准（0 dBFS = 1.0234 Vrms 正弦，UT61E 真有效值万用表实测）：
#   已测试型号（INPUT GAIN -15 dB / OUTPUT LEVEL 94 dB SPL）：读数 -22.8 → 实测 -22.58 dBu（0.05755 Vrms ≈ 0.0576 V）
#   即 dBu = 读数 + 0.22；有效值电压 Vrms = 0.7746 × 10^(dBu/20)；dBV = 20·log10(Vrms) = dBu - 2.2144。
# 下表预存各型号的换算修正值（dB），检测到对应型号自动套用（键名为设备返回的型号标识）。
MODEL_METER_OFFSETS = {
    "KH80": 0.22,         # 实测标定（-22.8 → -22.58 dBu → 0.05755 Vrms ≈ 0.0576 V）
    "KH120II": 0.0,
    "KH120IIAES67": 0.0,
    "KH150": 0.0,
    "KH310": 0.0,
    "KH310A": 0.0,
    "KH310II": 0.0,
    "KH750": 0.0,
    "KH750AES67": 0.0,
    "KH805II": 0.0,
    "KH810II": 0.0,
    "KH870II": 0.0,
}
GENERIC_METER_OFFSET = 0.0


def meter_profile_for(product):
    """按设备型号名匹配预存的电平→电压换算数据（忽略空格、大小写与 AES67/DSP 等后缀）。"""
    key = "".join(ch for ch in str(product or "").upper() if ch.isalnum())
    if key in MODEL_METER_OFFSETS:
        return MODEL_METER_OFFSETS[key]
    for suffix in ("AES67", "DSP", "AG", "AW", "DG", "W", "G", "EU", "UK", "US", "CCC"):
        if key.endswith(suffix) and key[:-len(suffix)] in MODEL_METER_OFFSETS:
            return MODEL_METER_OFFSETS[key[:-len(suffix)]]
    best = None
    for k in MODEL_METER_OFFSETS:
        if key.startswith(k) and (best is None or len(k) > len(best)):
            best = k
    if best is not None:
        return MODEL_METER_OFFSETS[best]
    return GENERIC_METER_OFFSET


def bind_hold(widget, action, delay_ms=400, repeat_ms=57, on_release=None):
    """鼠标按住按钮时持续触发 action；松开或移出后停止，可选 on_release。"""
    state = {"held": False, "job": None}

    def is_disabled():
        try:
            return str(widget.cget("state")) == "disabled"
        except Exception:
            return False

    def cancel_job():
        if state["job"] is not None:
            try:
                widget.after_cancel(state["job"])
            except Exception:
                pass
            state["job"] = None

    def repeat():
        if not state["held"]:
            return
        if is_disabled():
            stop()
            return
        action()
        state["job"] = widget.after(repeat_ms, repeat)

    def start(_e=None):
        if is_disabled() or state["held"]:
            return
        cancel_job()
        state["held"] = True
        action()
        state["job"] = widget.after(delay_ms, repeat)

    def stop(_e=None):
        was = state["held"]
        state["held"] = False
        cancel_job()
        if was and on_release is not None:
            on_release()

    widget.bind("<ButtonPress-1>", start, add="+")
    widget.bind("<ButtonRelease-1>", stop, add="+")
    widget.bind("<Leave>", stop, add="+")

# ---------------------------------------------------------------- interfaces

_PS_IFACES = r"""
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;
$out = @();
foreach ($a in Get-NetAdapter) {
  if ($a.Status -ne 'Up') { continue }
  $ips = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -ErrorAction SilentlyContinue);
  $v4 = @($ips | Where-Object { $_.AddressFamily -eq 'IPv4' -and $_.IPAddress -notlike '169.254.*' } | ForEach-Object { $_.IPAddress });
  $v6 = @($ips | Where-Object { $_.AddressFamily -eq 'IPv6' -and $_.IPAddress -like 'fe80*' } | ForEach-Object { $_.IPAddress });
  $out += [pscustomobject]@{
    ifIndex = [int]$a.ifIndex; name = [string]$a.Name;
    desc = [string]$a.InterfaceDescription; speed = [string]$a.LinkSpeed;
    ipv4 = ($v4 -join ','); ipv6 = ($v6 -join ',')
  }
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out) -Compress }
"""


def list_interfaces():
    """枚举处于 Up 状态的网卡（含网桥、Wi-Fi、虚拟网桥等），失败返回空列表。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PS_IFACES],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        txt = (r.stdout or "").strip()
        if not txt:
            return []
        data = json.loads(txt)
        if isinstance(data, dict):
            data = [data]
        out = []
        for d in data:
            if int(d.get("ifIndex", 0)) <= 0:
                continue
            if "loopback" in (d.get("desc", "") + d.get("name", "")).lower():
                continue
            out.append({
                "ifIndex": int(d["ifIndex"]),
                "name": d.get("name", ""),
                "desc": d.get("desc", ""),
                "speed": d.get("speed", ""),
                "ipv4": [x for x in (d.get("ipv4") or "").split(",") if x],
                "ipv6": [x for x in (d.get("ipv6") or "").split(",") if x],
            })
        out.sort(key=lambda x: x["ifIndex"])
        return out
    except Exception:
        return []


# ---------------------------------------------------------------- mDNS

def _enc_name(name):
    out = b""
    for part in name.split("."):
        if part:
            out += bytes([len(part)]) + part.encode()
    return out + b"\x00"


def _parse_name(data, off):
    labels = []
    jumped = False
    orig = off
    while off < len(data):
        l = data[off]
        if l == 0:
            off += 1
            break
        if (l & 0xC0) == 0xC0:
            ptr = ((l & 0x3F) << 8) | data[off + 1]
            if not jumped:
                orig = off + 2
            jumped = True
            off = ptr
            continue
        labels.append(data[off + 1:off + 1 + l].decode("latin1"))
        off += 1 + l
    return ".".join(labels), (orig if jumped else off)


def _parse_msg(data):
    if len(data) < 12:
        return []
    _, _, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
    off = 12
    for _ in range(qd):
        _, off = _parse_name(data, off)
        off += 4
    recs = []
    for _ in range(an + ns + ar):
        if off >= len(data):
            break
        name, off = _parse_name(data, off)
        if off + 10 > len(data):
            break
        rtype, rclass, ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rstart = off
        rdata = data[off:off + rdlen]
        off += rdlen
        rec = {"name": name, "type": rtype}
        if rtype == 12:  # PTR
            rec["val"], _ = _parse_name(data, rstart)
        elif rtype == 33:  # SRV
            prio, weight, port = struct.unpack("!HHH", rdata[:6])
            tgt, _ = _parse_name(data, rstart + 6)
            rec["val"] = {"port": port, "target": tgt}
        elif rtype == 16:  # TXT
            i = 0
            txts = []
            while i < len(rdata):
                n = rdata[i]
                txts.append(rdata[i + 1:i + 1 + n].decode("latin1"))
                i += 1 + n
            rec["val"] = txts
        elif rtype == 28:  # AAAA
            rec["val"] = socket.inet_ntop(socket.AF_INET6, rdata[:16])
        elif rtype == 1:  # A
            rec["val"] = socket.inet_ntop(socket.AF_INET, rdata[:4])
        recs.append(rec)
    return recs


def _mdns_packet():
    hdr = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
    return hdr + _enc_name(SERVICE) + struct.pack("!HH", 12, 1)


def discover(if_indices, timeout=3.0):
    """在给定网卡上发送标准 mDNS PTR 查询并收集 _ssc._tcp 设备。

    返回列表，每项：instance / host / port / txt / addrs=[(family, ip, scope)]
    同时返回 (不重复实例的) 发现日志列表。
    """
    devs = {}
    hosts = {}
    logs = []

    def rec_for(inst):
        k = inst.lower().rstrip(".")
        if k not in devs:
            devs[k] = {"instance": inst.rstrip("."), "host": "", "port": 0,
                       "txt": {}, "addrs": []}
        return devs[k]

    def handle(data, scope, src_ip):
        try:
            recs = _parse_msg(data)
        except Exception:
            return
        for r in recs:
            n = r["name"].lower().rstrip(".")
            if r["type"] == 12 and n == SERVICE:
                rec_for(r["val"])
            elif r["type"] == 33:
                # SRV 的 owner 是实例名
                d = rec_for(r["name"])
                d["host"] = r["val"]["target"].rstrip(".")
                d["port"] = r["val"]["port"]
            elif r["type"] == 16:
                d = rec_for(r["name"])
                for kv in r["val"]:
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        d["txt"][k] = v
            elif r["type"] in (28, 1):
                fam = "v6" if r["type"] == 28 else "v4"
                hosts.setdefault(n, {}).setdefault("addrs", []).append((fam, r["val"], scope))

    # ---------- IPv6 mDNS ----------
    q = _mdns_packet()
    q_qu = q[:-2] + struct.pack("!H", 0x8001)
    joined = []
    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s6.bind(("::", 5353))
        s6.settimeout(0.25)
        for idx in if_indices:
            try:
                s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, idx)
                s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
                s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                              socket.inet_pton(socket.AF_INET6, "ff02::fb") + struct.pack("@I", idx))
                joined.append(idx)
            except OSError as e:
                logs.append("IPv6 组播加入失败 ifIndex=%d: %s" % (idx, e))
        t0 = time.time()
        sends = 0
        while time.time() - t0 < timeout:
            if sends < 3 and time.time() - t0 >= sends * 1.0:
                for idx in joined:
                    try:
                        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, idx)
                        s6.sendto(q, ("ff02::fb", 5353, 0, idx))
                        s6.sendto(q_qu, ("ff02::fb", 5353, 0, idx))
                    except OSError:
                        pass
                sends += 1
            try:
                data, src = s6.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            scope = src[3] if isinstance(src, tuple) and len(src) >= 4 else 0
            handle(data, scope, src[0] if isinstance(src, tuple) else "")
        s6.close()
    except OSError as e:
        logs.append("IPv6 mDNS 套接字不可用: %s" % e)

    # ---------- IPv4 mDNS（尽力而为，覆盖纯 IPv4 的交换机/路由器环境） ----------
    try:
        s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("", 5353))
        s4.settimeout(0.25)
        joined4 = []
        for idx in if_indices:
            try:
                mreq = socket.inet_aton("224.0.0.251") + struct.pack("@I", idx)
                s4.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                joined4.append(idx)
            except OSError:
                pass
        if joined4:
            t0 = time.time()
            sent = False
            while time.time() - t0 < 1.0:
                if not sent:
                    for dst in ("224.0.0.251",):
                        try:
                            s4.sendto(q, (dst, 5353))
                        except OSError:
                            pass
                    sent = True
                try:
                    data, src = s4.recvfrom(9000)
                except socket.timeout:
                    continue
                except OSError:
                    break
                handle(data, 0, src[0] if isinstance(src, tuple) else "")
        s4.close()
    except OSError:
        pass

    # ---------- 归并地址 ----------
    out = []
    for d in devs.values():
        hl = d["host"].lower().rstrip(".")
        addrs = []
        if hl and hl in hosts:
            for a in hosts[hl].get("addrs", []):
                if a not in addrs:
                    addrs.append(a)
        d["addrs"] = addrs
        if d["port"] <= 0:
            d["port"] = 45
        # 过滤明显不是 SSC 设备的条目（没有任何 TXT 也没有 AAAA/A）
        if not d["txt"] and not addrs:
            continue
        out.append(d)
    out.sort(key=lambda x: x["instance"].lower())
    return out, logs


# ---------------------------------------------------------------- SSC

def _err_text(txt):
    if "not acceptable" in txt:
        return "设备拒绝：数值超出允许范围（%s）" % txt[:140]
    return "设备返回错误: %s" % txt[:200]


def path_to_query(path):
    parts = [p for p in path.strip().split("/") if p]
    obj = None
    for p in reversed(parts):
        obj = {p: None} if obj is None else {p: obj}
    return obj


def assert_read_only(obj):
    """只读保护：递归确认请求树中所有叶子都是 null，否则拒绝发送。"""
    if isinstance(obj, dict):
        for v in obj.values():
            assert_read_only(v)
    elif obj is not None:
        raise RuntimeError("只读演示版拒绝发送非 null 叶子（写入指令）: %r" % (obj,))


def ssc_query(conn, path, timeout=2.0):
    """向 SSC 设备发送只读查询。conn = (ip, port, scope)。"""
    if not READ_ONLY:
        raise RuntimeError("application is read-only")
    ip, port, scope = conn
    tree = path_to_query(path)
    assert_read_only(tree)  # 再次硬校验
    payload = json.dumps(tree, separators=(",", ":")) + "\r\n"
    if ":" in ip:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port, 0, scope or 0))
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port))
    try:
        s.sendall(payload.encode("utf-8"))
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if buf.endswith(b"\r\n"):
                break
    finally:
        s.close()
    txt = buf.decode("utf-8", "replace").strip()
    if not txt:
        raise RuntimeError("空响应")
    resp = json.loads(txt)
    cur = resp
    for p in [x for x in path.strip().split("/") if x]:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            raise RuntimeError(_err_text(txt))
    if isinstance(cur, dict) and "osc" in cur:
        raise RuntimeError(_err_text(txt))
    return cur


def ssc_read_meter(conn, path="/m/audio", timeout=0.8):
    """读取实时输入电平节点 /m/audio（dB，范围 -114..0；静音/无信号时可能为 -inf）。

    注意：部分固件 1_3_8 的电平采样偶尔会卡死在 -inf，即使音箱正常出声；
    断电重启音箱后恢复（实测重启后 REW -20 dBFS 白噪声读数为 -20.1 / -20.5 dB）。
    """
    ip, port, scope = conn
    tree = path_to_query(path)
    assert_read_only(tree)
    payload = json.dumps(tree, separators=(",", ":")) + "\r\n"
    if ":" in ip:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port, 0, scope or 0))
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port))
    try:
        s.sendall(payload.encode("utf-8"))
        buf = b""
        while b"\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    txt = buf.decode("utf-8", "replace").strip()
    return _parse_meter_text(txt)


def _parse_meter_text(txt):
    """解析 /m/audio 原始响应（固件会返回非标准 JSON 的 -inf）。"""
    if not txt or "error" in txt or "osc" in txt:
        raise RuntimeError(txt[:120] or "空响应")
    body = txt.rstrip("}").rstrip()
    idx = body.rfind(":")
    if idx < 0:
        raise RuntimeError(txt[:120])
    tok = body[idx + 1:].strip().lower()
    if tok in ("-inf", "-infinity", "-∞"):
        return float("-inf")
    if tok in ("inf", "infinity"):
        return float("inf")
    return float(tok)


def _parse_meter_and_temperature(txt):
    """解析同时查询 m/audio 和 device/temperature 的 SSC 响应，返回 (音频电平, 温度开尔文)。"""
    if not txt or "error" in txt or "osc" in txt:
        raise RuntimeError(txt[:120] or "空响应")
    s = txt.strip()
    # 固件返回的 -inf / inf 不是标准 JSON，转成 Python json 可识别的写法
    s = re.sub(r'(?i)(?<![A-Za-z0-9_])-inf(?:inity)?\b', '-Infinity', s)
    s = re.sub(r'(?i)(?<![A-Za-z0-9_])inf(?:inity)?\b', 'Infinity', s)
    try:
        obj = json.loads(s)
    except Exception:
        return _parse_meter_text(txt), None
    audio = None
    temp_k = None
    if isinstance(obj, dict):
        m = obj.get("m")
        if isinstance(m, dict):
            v = m.get("audio")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                audio = float(v)
        dev = obj.get("device")
        if isinstance(dev, dict):
            v = dev.get("temperature")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                temp_k = float(v)
    return audio, temp_k


# 写入白名单：只允许以下已经实测确认的 SSC 路径
SIDE_CONFIG_FILENAME = "sides.json"


def app_data_dir():
    """程序数据目录：打包运行时为 exe 所在目录，否则为脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def load_side_config(directory):
    """读取安装目录下的左右位置映射配置；返回 {"left_serial": ..., "right_serial": ...} 或 {}。"""
    path = os.path.join(directory, SIDE_CONFIG_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            return {}
        return {
            "left_serial": str(obj.get("left_serial") or "").strip(),
            "right_serial": str(obj.get("right_serial") or "").strip(),
        }
    except Exception:
        return {}


def save_side_config(directory, left_serial, right_serial):
    """把左右音箱的序列号与位置写入程序目录下的 sides.json。"""
    path = os.path.join(directory, SIDE_CONFIG_FILENAME)
    tmp = path + ".tmp"
    obj = {
        "left_serial": str(left_serial or ""),
        "right_serial": str(right_serial or ""),
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


WRITABLE_PATHS = {
    "/ui/logo/brightness",
    "/device/identify/logo",
    "/device/save_settings",
    "/device/standby/auto_standby_time",
    "/device/standby/level",
    "/audio/out/level",
    "/audio/out/delay",
    "/audio/out/phase_correction",
    "/audio/in/phase_invert",
    "/audio/out/equalizer/enabled",
    "/audio/out/equalizer/frequency",
    "/audio/out/equalizer/q",
    "/audio/out/equalizer/boost",
    "/audio/out/equalizer/gain",
}


def ssc_write_immediate(conn, path, value, timeout=2.5):
    """发送 SSC 写入。仅允许 WRITABLE_PATHS 白名单内的路径，其余一律拒绝。"""
    if path not in WRITABLE_PATHS:
        raise RuntimeError("拒绝写入未在白名单中的路径 %s" % path)
    ip, port, scope = conn
    tree = value
    for p in reversed([x for x in path.strip("/").split("/") if x]):
        tree = {p: tree}
    payload = json.dumps(tree, separators=(",", ":")) + "\r\n"
    if ":" in ip:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port, 0, scope or 0))
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, port))
    try:
        s.sendall(payload.encode("utf-8"))
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if buf.endswith(b"\r\n"):
                break
    finally:
        s.close()
    txt = buf.decode("utf-8", "replace").strip()
    if not txt:
        raise RuntimeError("空响应")
    resp = json.loads(txt)
    cur = resp
    for p in [x for x in path.strip("/").split("/") if x]:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            raise RuntimeError(_err_text(txt))
    if isinstance(cur, dict) and "osc" in cur:
        raise RuntimeError(_err_text(txt))
    return cur


SNAPSHOT_PATHS = [
    "/device/identity/version",
    "/device/identity/product",
    "/device/identity/serial",
    "/device/name",
    "/device/standby/enabled",
    "/device/standby/auto_standby_time",
    "/device/standby/level",
    "/ui/logo/brightness",
    "/ui/input_gain",
    "/ui/output_level",
    "/audio/in/phase_invert",
    "/audio/out/level",
    "/audio/out/delay",
    "/audio/out/phase_correction",
    "/audio/out/equalizer/type",
    "/audio/out/equalizer/enabled",
    "/audio/out/equalizer/frequency",
    "/audio/out/equalizer/q",
    "/audio/out/equalizer/boost",
    "/audio/out/equalizer/gain",
]


def candidate_conns(dev, if_indices):
    """按可靠性给出连接候选 (ip, port, scope)。"""
    port = dev["port"]
    v6_scoped, v6_free, v4 = [], [], []
    for fam, ip, scope in dev["addrs"]:
        if fam == "v4":
            v4.append((ip, port, 0))
        elif scope:
            v6_scoped.append((ip, port, scope))
        else:
            v6_free.append((ip, port, 0))
    out = list(v6_scoped)
    for fam, ip, scope in dev["addrs"]:
        if fam == "v6" and (ip, port, 0) in v6_free:
            if ip.lower().startswith("fe80"):
                for idx in if_indices:
                    out.append((ip, port, idx))
            else:
                out.append((ip, port, 0))
    out += v4
    # 去重
    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def read_device(dev, if_indices, log=None):
    """连接设备并读取全部只读快照；成功返回 device dict，失败抛异常。"""
    last_err = None
    conn = None
    for c in candidate_conns(dev, if_indices):
        try:
            ssc_query(c, "/device/identity/version", timeout=1.2)
            conn = c
            break
        except Exception as e:
            last_err = e
    if conn is None:
        raise RuntimeError("无法建立 SSC 连接: %s" % last_err)
    cfg = {}
    for p in SNAPSHOT_PATHS:
        try:
            cfg[p] = ssc_query(conn, p)
            if log:
                log("SSC 读取 %s -> %s" % (p, _short(cfg[p])))
        except Exception as e:
            cfg[p] = None
            if log:
                log("SSC 读取 %s 失败: %s" % (p, e))
    d = dict(dev)
    d["conn"] = conn
    d["cfg"] = cfg
    return d


def _short(v, n=48):
    s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
    return s if len(s) <= n else s[:n] + "…"


def scan_and_read(if_indices, log=None, timeout=3.0):
    devs, dlogs = discover(if_indices, timeout=timeout)
    if log:
        for l in dlogs:
            log(l)
        log("mDNS 发现 %d 台候选设备" % len(devs))
    result, errors = [], []
    for dev in devs:
        if log:
            log("发现 %s (%s) addr=%s" % (dev["instance"], dev["txt"].get("model", "?"),
                                          dev["addrs"]))
        if not dev["addrs"]:
            errors.append("%s: 无地址记录" % dev["instance"])
            continue
        try:
            result.append(read_device(dev, if_indices, log=log))
        except Exception as e:
            errors.append("%s: %s" % (dev["instance"], e))
            if log:
                log("读取失败 %s: %s" % (dev["instance"], e))
    return result, errors


# ---------------------------------------------------------------- data model

def eq_from_cfg(cfg):
    def arr(key, default):
        v = cfg.get("/audio/out/equalizer/" + key)
        if not isinstance(v, list):
            return default
        v = list(v) + default[len(v):]
        return v[:10]
    return {
        "enabled": [bool(x) for x in arr("enabled", [False] * 10)],
        "frequency": [float(x) for x in arr("frequency", [1000.0] * 10)],
        "q": [float(x) for x in arr("q", [1.0] * 10)],
        "boost": [float(x) for x in arr("boost", [0.0] * 10)],
        "gain": [float(x) for x in arr("gain", [0.0] * 10)],
        "type": arr("type", ["PARAMETRIC"] * 10),
    }


def fmt_num(v, dec=2):
    s = ("%." + str(dec) + "f") % v
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def format_eq_preset(model, device_label=""):
    """把 10 段 PEQ 参数格式化为可读的 TXT 方案文本（# 开头为注释行）。"""
    if len(model) != 10:
        raise ValueError("EQ 数据必须包含 10 段 PEQ 参数")
    label = str(device_label or "未连接设备").replace("\r", " ").replace("\n", " ").strip()
    lines = [
        "# Neumann Controller EQ 方案文件",
        "# 版本: 1",
        "# 导出时间: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "# 设备: %s" % label,
        "#",
        "# 说明: 以 # 开头的行是注释；每个 Band 为一段 PEQ，共 10 段。",
        "# 字段: Band(1-10), Enabled(1=启用/0=关闭), Frequency(Hz, 10-24000), Q(0.1-16), Gain(dB, -20-12)",
        "# 注意: 导入只会修改界面参数，不会写入音箱；需点击“写入此音箱”或“写入全部音箱”才会写入设备。",
        "#",
    ]
    for i, b in enumerate(model, 1):
        lines += [
            "Band: %d" % i,
            "Enabled: %d" % (1 if b.get("enabled") else 0),
            "Frequency: %.1f" % round(float(b["frequency"]), 1),
            "Q: %.2f" % round(float(b["q"]), 2),
            "Gain: %.2f" % round(float(b["boost"]), 2),
            "",
        ]
    return "\n".join(lines)


def parse_eq_preset(text):
    """解析 TXT 格式 EQ 方案，返回 10 段 PEQ 模型；格式或范围错误时抛 ValueError。"""
    bands = {}
    current = None
    for lineno, raw in enumerate(str(text).splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError("第 %d 行格式错误：应为 Key: Value" % lineno)
        key, val = line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if not val:
            raise ValueError("第 %d 行字段 %s 缺少值" % (lineno, key or "?"))
        if key == "band":
            try:
                idx = int(val)
            except ValueError:
                raise ValueError("第 %d 行 Band 必须是 1-10 的整数" % lineno)
            if not 1 <= idx <= 10:
                raise ValueError("第 %d 行 Band 超出范围（1-10）：%s" % (lineno, val))
            if idx in bands:
                raise ValueError("第 %d 行 Band %d 重复" % (lineno, idx))
            current = {"band": idx}
            bands[idx] = current
            continue
        if key == "boost":
            key = "gain"
        if key not in ("enabled", "frequency", "q", "gain"):
            raise ValueError("第 %d 行未知字段：%s" % (lineno, key))
        if current is None:
            raise ValueError("第 %d 行字段 %s 出现在 Band 之前" % (lineno, key))
        if key in current:
            raise ValueError("第 %d 行字段重复：%s" % (lineno, key))
        if key == "enabled":
            low = val.lower()
            if low in ("1", "true", "yes", "on", "启用", "开"):
                current[key] = True
            elif low in ("0", "false", "no", "off", "关闭", "关"):
                current[key] = False
            else:
                raise ValueError("第 %d 行 Enabled 只能是 1/0（或 true/false）" % lineno)
            continue
        try:
            num = float(val.replace(",", "."))
        except ValueError:
            raise ValueError("第 %d 行 %s 不是有效数字：%s" % (lineno, key, val))
        if not math.isfinite(num):
            raise ValueError("第 %d 行 %s 必须是有限数字" % (lineno, key))
        if key == "frequency":
            lo, hi = LIMITS["frequency"]
            if not lo <= num <= hi:
                raise ValueError("第 %d 行 Frequency 超出范围（%g - %g Hz）：%s" % (lineno, lo, hi, val))
            num = round(num, 1)
        elif key == "q":
            lo, hi = LIMITS["q"]
            if not lo <= num <= hi:
                raise ValueError("第 %d 行 Q 超出范围（%g - %g）：%s" % (lineno, lo, hi, val))
            num = round(num, 2)
        else:
            lo, hi = LIMITS["boost"]
            if not lo <= num <= hi:
                raise ValueError("第 %d 行 Gain 超出范围（%g - %g dB）：%s" % (lineno, lo, hi, val))
            num = round(num, 2)
        current[key] = num
    if len(bands) != 10:
        raise ValueError("需要恰好 10 组 PEQ 参数，当前找到 %d 组" % len(bands))
    out = []
    for idx in range(1, 11):
        if idx not in bands:
            raise ValueError("缺少 Band %d" % idx)
        b = bands[idx]
        missing = [k for k in ("enabled", "frequency", "q", "gain") if k not in b]
        if missing:
            raise ValueError("Band %d 缺少字段：%s" % (idx, "、".join(missing)))
        out.append({
            "enabled": bool(b["enabled"]),
            "frequency": float(b["frequency"]),
            "q": float(b["q"]),
            "boost": float(b["gain"]),
        })
    return out


# ---------------------------------------------------------------- REW 集成
REW_REG_PATH = r"Software\JavaSoft\Prefs\room eq wizard"
REW_API_BASE = "http://127.0.0.1:4735"
REW_DOWNLOAD_URL = "https://www.roomeqwizard.com/"
REW_API_DOWNLOAD_URL = "https://www.avnirvana.com/threads/rew-api-beta-releases.12981/"
# REW 的 Java Preferences 字符串会把大写字母编码为 /X（如 /C/L/A/S/S/I/C = CLASSIC）
REW_KH80_REG_CONFIG = {
    "equaliser": "/Configurable /P/E/Q",
    "eqnumregular": "10",
    "eqnumxover": "0",
    "eqsamplerateval": "48000",
    "eqminfreq": "10.0",
    "eqmaxfreq": "24000.0",
    "eqfreqstep": "0.1",
    "eqmingain": "-20.0",
    "eqmaxgain": "12.0",
    "eqgainstep": "0.1",
    "eqminq": "0.1",
    "eqmaxq": "16.0",
    "eqqstep": "0.01",
    "eqpeqformat": "/C/L/A/S/S/I/C",
}


def rew_file_version(path):
    """读取 Windows PE 文件的数值版本号，返回 (major, minor, build, revision) 或 None。"""
    try:
        import ctypes
        from ctypes import wintypes
        ver = ctypes.windll.version
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        handle = wintypes.DWORD()
        size = ver.GetFileVersionInfoSizeW(path, ctypes.byref(handle))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return None

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
            ]

        ptr = ctypes.c_void_p()
        length = wintypes.UINT()
        ver.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        ver.VerQueryValueW.restype = wintypes.BOOL
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return None
        info = ctypes.cast(ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
        return ((ms >> 16) & 0xffff, ms & 0xffff, (ls >> 16) & 0xffff, ls & 0xffff)
    except Exception:
        return None


def rew_version_supports_api(version):
    return bool(version) and (version[0], version[1]) >= (5, 40)


def find_rew_exe():
    """查找本机安装的 REW 可执行文件；找不到返回 None。"""
    import shutil
    candidates = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(os.path.join(base, "REW", "roomeqwizard.exe"))
    found = shutil.which("roomeqwizard.exe")
    if found:
        candidates.append(found)
    try:
        import winreg
        uninstall_roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for root_key, sub_key in uninstall_roots:
            try:
                with winreg.OpenKey(root_key, sub_key) as uk:
                    count = winreg.QueryInfoKey(uk)[0]
                    for i in range(count):
                        try:
                            sub_name = winreg.EnumKey(uk, i)
                            with winreg.OpenKey(uk, sub_name) as sk:
                                try:
                                    disp = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                                except Exception:
                                    disp = ""
                                if "room eq wizard" not in disp.lower() and "rew" not in disp.lower():
                                    continue
                                for val_name in ("DisplayIcon", "InstallLocation", "UninstallString"):
                                    try:
                                        raw = str(winreg.QueryValueEx(sk, val_name)[0]).strip()
                                    except Exception:
                                        continue
                                    raw = raw.strip('"').split(",")[0].strip('"')
                                    if raw.lower().endswith("roomeqwizard.exe"):
                                        candidates.append(raw)
                                    else:
                                        folder = raw if os.path.isdir(raw) else os.path.dirname(raw)
                                        if folder:
                                            candidates.append(os.path.join(folder, "roomeqwizard.exe"))
                        except Exception:
                            continue
            except Exception:
                continue
    except Exception:
        pass
    for path in candidates:
        try:
            if path and os.path.isfile(path):
                return os.path.abspath(path)
        except Exception:
            continue
    return None


def rew_api_request(path, method="GET", payload=None, timeout=2.5):
    """访问 REW 本地 REST API，返回解析后的 JSON（空响应返回 None）。"""
    url = REW_API_BASE + path
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def rew_api_available(timeout=1.0):
    try:
        rew_api_request("/version", timeout=timeout)
        return True
    except Exception:
        return False


def rew_process_running():
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq roomeqwizard.exe", "/NH"],
            capture_output=True, text=True, encoding="mbcs", errors="replace",
            timeout=5, creationflags=flags)
        return "roomeqwizard.exe" in (r.stdout or "").lower()
    except Exception:
        return False


def _rew_log_paths():
    base = os.path.join(os.path.expanduser("~"), "REW")
    candidates = [os.path.join(base, "rew_output.txt")]
    try:
        for name in os.listdir(base):
            if name.lower().startswith("roomeq_wizard") and name.lower().endswith(".log.txt"):
                candidates.append(os.path.join(base, name))
    except Exception:
        pass
    return candidates


def rew_log_snapshot():
    """记录当前 REW 日志大小，用于只检查本次启动后新写入的日志。"""
    snap = {}
    for path in _rew_log_paths():
        try:
            snap[path] = os.path.getsize(path)
        except Exception:
            snap[path] = 0
    return snap


def rew_api_unsupported_in_log(since=None, snapshot=None):
    """检查 REW 本次启动日志是否报告不支持 API（只检查新追加内容，避免旧日志误判）。"""
    for path in _rew_log_paths():
        try:
            if since is not None and os.path.getmtime(path) < since - 1.0:
                continue
            start = 0
            if snapshot is not None:
                start = int(snapshot.get(path, 0) or 0)
                if os.path.getsize(path) < start:
                    start = 0
            with open(path, "rb") as f:
                if start:
                    f.seek(max(0, start - 200))
                data = f.read()[-16000:].lower()
            if b"api not supported in this build" in data:
                return True
        except Exception:
            continue
    return False


def rew_registry_matches_config():
    """检查 REW 注册表里的 Configurable PEQ 限值是否已经是本程序要写入的 KH80 配置。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REW_REG_PATH) as k:
            for name, want in REW_KH80_REG_CONFIG.items():
                try:
                    got = str(winreg.QueryValueEx(k, name)[0])
                except FileNotFoundError:
                    return False
                if name in ("equaliser", "eqpeqformat"):
                    if got != want:
                        return False
                else:
                    try:
                        if abs(float(got) - float(want)) > 1e-6:
                            return False
                    except ValueError:
                        if got != want:
                            return False
        return True
    except Exception:
        return False


def write_rew_registry_config():
    """写入 REW 的 Configurable PEQ 与 KH80 限值配置；返回被修改前的旧值快照。"""
    import winreg
    old_values = {}
    with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, REW_REG_PATH, 0,
            winreg.KEY_READ | winreg.KEY_WRITE) as k:
        for name in REW_KH80_REG_CONFIG:
            try:
                old_values[name] = winreg.QueryValueEx(k, name)[0]
            except FileNotFoundError:
                pass
        for name, value in REW_KH80_REG_CONFIG.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))
    return old_values


def _rew_find_configurable_peq(entries):
    if isinstance(entries, dict):
        for key in ("equalisers", "items", "entries", "data"):
            if isinstance(entries.get(key), list):
                entries = entries[key]
                break
    if not isinstance(entries, list):
        raise RuntimeError("REW 返回的 EQ 设备列表格式异常")
    for entry in entries:
        if isinstance(entry, dict):
            model = str(entry.get("model") or entry.get("name") or "")
            if "configurable peq" in model.lower():
                return entry
    raise RuntimeError("REW 的 EQ 设备列表中未找到 Configurable PEQ")


def _rew_api_change(path, payload, timeout=3.0):
    """修改 REW 设置：优先 POST，接口不接受 POST 时尝试 PUT。"""
    try:
        return rew_api_request(path, method="POST", payload=payload, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            return rew_api_request(path, method="PUT", payload=payload, timeout=timeout)
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace").strip()
        except Exception:
            pass
        raise RuntimeError("REW API %s 失败：HTTP %s%s" % (
            path, e.code, (" - " + detail) if detail else ""))


def rew_selected_measurement_id():
    """读取 REW 当前选中的测量序号；没有选中返回 None。"""
    data = rew_api_request("/measurements/selected", timeout=3.0)
    if data is None or isinstance(data, bool):
        return None
    if isinstance(data, (int, float)):
        idx = int(data)
        return idx if idx > 0 else None
    if isinstance(data, str):
        s = data.strip()
        try:
            idx = int(float(s))
            return idx if idx > 0 else None
        except ValueError:
            return None
    if isinstance(data, dict):
        for key in ("index", "selected", "selectedIndex", "id", "measurement"):
            if key in data:
                try:
                    idx = int(data[key])
                    return idx if idx > 0 else None
                except Exception:
                    pass
    return None


def rew_apply_configurable_peq_to_selected(log_fn=None):
    """把 REW 默认 EQ 设备和当前选中测量都设为 Configurable PEQ；部分失败返回提示而不中断。"""
    entries = rew_api_request("/eq/equalisers", timeout=3.0)
    entry = _rew_find_configurable_peq(entries)
    notes = []
    try:
        _rew_api_change("/eq/default-equaliser", entry, timeout=3.0)
    except Exception as e:
        notes.append("默认 EQ 设备设置失败：%s" % e)
        if log_fn:
            log_fn("REW：设置默认 EQ 设备失败：%s" % e, "err")
    mid = rew_selected_measurement_id()
    if mid:
        try:
            _rew_api_change("/measurements/%d/equaliser" % mid, entry, timeout=3.0)
            notes.insert(0, "当前测量 #%d 已切换为 Configurable PEQ" % mid)
        except Exception as e:
            notes.append("当前测量 #%d 切换 Configurable PEQ 失败：%s（请在 REW 中手动选择 Configurable PEQ）" % (mid, e))
            if log_fn:
                log_fn("REW：当前测量切换 Configurable PEQ 失败：%s" % e, "err")
    else:
        notes.append("已设为默认 EQ 设备 Configurable PEQ（当前没有选中的测量）")
    return "；".join(notes)


def rew_read_selected_filters(log_fn=None):
    """读取 REW 当前选中测量的滤波器列表，返回 (测量序号, 原始滤波器列表)。"""
    mid = rew_selected_measurement_id()
    if not mid:
        raise RuntimeError("REW 中没有选中的测量，请先在 REW 中选中已完成的测量")
    # 如果该测量之前选的是别的 EQ 设备（例如 miniDSP Flex），自动切到 Configurable PEQ
    try:
        cur_eq = rew_api_request("/measurements/%d/equaliser" % mid, timeout=3.0)
        cur_model = ""
        if isinstance(cur_eq, dict):
            cur_model = str(cur_eq.get("model") or cur_eq.get("name") or "")
        if "configurable peq" not in cur_model.lower():
            entries = rew_api_request("/eq/equalisers", timeout=3.0)
            entry = _rew_find_configurable_peq(entries)
            _rew_api_change("/measurements/%d/equaliser" % mid, entry, timeout=3.0)
            if log_fn:
                log_fn("REW：测量 #%d 的 EQ 设备已自动切换为 Configurable PEQ" % mid)
    except Exception as e:
        raise RuntimeError("当前测量 #%d 不是 Configurable PEQ，自动切换失败：%s" % (mid, e))
    data = rew_api_request("/measurements/%d/filters" % mid, timeout=4.0)
    filters = data
    if isinstance(data, dict):
        for key in ("filters", "filterSettings", "items"):
            if isinstance(data.get(key), list):
                filters = data[key]
                break
    if not isinstance(filters, list):
        raise RuntimeError("REW 返回的滤波器数据格式异常")
    return mid, filters


def rew_filters_to_model(filters):
    """把 REW FilterSetting 列表转换为 KH80 10 段模型；返回 (model, green_flags)。"""
    if len(filters) > 10:
        raise ValueError("REW 返回 %d 段滤波器，超过 KH80 的 10 段限制" % len(filters))
    idx_ints = []
    for item in filters:
        if isinstance(item, dict):
            raw_idx = item.get("index")
            if isinstance(raw_idx, (int, float)) and not isinstance(raw_idx, bool):
                idx_ints.append(int(raw_idx))
    zero_based = bool(idx_ints) and min(idx_ints) == 0
    used = {}
    for pos, item in enumerate(filters):
        if not isinstance(item, dict):
            raise ValueError("REW 返回了无法识别的滤波器条目")
        raw_idx = item.get("index")
        if isinstance(raw_idx, (int, float)) and not isinstance(raw_idx, bool):
            band = int(raw_idx) + (1 if zero_based else 0)
        else:
            band = pos + 1
        ftype = str(item.get("type") or "").strip().lower()
        enabled = bool(item.get("enabled", False))
        if not enabled or ftype in ("", "none", "off", "disabled", "null"):
            continue
        if band < 1 or band > 10:
            raise ValueError("REW 第 %d 段超出 KH80 的 10 段范围" % band)
        if ftype not in ("pk", "peaking", "parametric"):
            raise ValueError("第 %d 段滤波器类型 %r 不是 KH80 支持的参量 PEQ (PK)" % (
                band, item.get("type")))
        try:
            freq = float(item.get("frequency"))
            q = float(item.get("q"))
            gain = float(item.get("gaindB"))
        except (TypeError, ValueError):
            raise ValueError("第 %d 段缺少有效的 frequency / q / gaindB" % band)
        if not all(math.isfinite(v) for v in (freq, q, gain)):
            raise ValueError("第 %d 段包含非有限数值" % band)
        lo, hi = LIMITS["frequency"]
        if freq < lo - 1e-6 or freq > hi + 1e-6:
            raise ValueError("第 %d 段频率 %g Hz 超出 KH80 范围（%g - %g Hz）" % (
                band, freq, lo, hi))
        lo, hi = LIMITS["q"]
        if q < lo - 1e-6 or q > hi + 1e-6:
            raise ValueError("第 %d 段 Q=%g 超出 KH80 范围（%g - %g）" % (
                band, q, lo, hi))
        lo, hi = LIMITS["boost"]
        if gain < lo - 1e-6 or gain > hi + 1e-6:
            raise ValueError("第 %d 段增益 %g dB 超出 KH80 范围（%g - %+g dB）" % (
                band, gain, lo, hi))
        if band in used:
            raise ValueError("REW 返回了重复的第 %d 段滤波器" % band)
        used[band] = {
            "frequency": round(freq, 1),
            "q": round(q, 2),
            "boost": round(gain, 2),
        }
    if not used:
        raise ValueError("REW 当前选中的测量没有启用的 PEQ 滤波器")
    model = []
    green = []
    for band in range(1, 11):
        if band in used:
            b = used[band]
            model.append({"enabled": True, "frequency": b["frequency"],
                          "q": b["q"], "boost": b["boost"]})
            green.append(True)
        else:
            model.append({"enabled": False, "frequency": 1000.0, "q": 1.0, "boost": 0.0})
            green.append(False)
    return model, green


# ---------------------------------------------------------------- GUI

def run_gui():
    import tkinter as tk
    from tkinter import ttk

    BG = "#f2f4f8"
    CARD = "#ffffff"
    INK = "#1c2430"
    MUTED = "#627186"
    LINE = "#d9e0e9"
    ACCENT = "#0a66c2"
    OK = "#1a7f37"
    WARN = "#9a6700"

    root = tk.Tk()
    root.title("Neumann 控制台")
    try:
        _base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        _icon = os.path.join(_base, "app.ico")
        root.iconbitmap(_icon)
        root.iconbitmap(default=_icon)
    except Exception:
        pass
    root.geometry("1340x970")
    root.minsize(1180, 840)
    root.configure(bg=BG)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("TCombobox", padding=3)

    log_queue = []
    panels = []
    state = {"ifaces": [], "scanning": False, "devices": [], "writing": False, "swapping": False,
             "rew_busy": False, "meter_feeds": {}, "meter_lock": threading.Lock()}

    class MeterFeed:
        """每只音箱一条持久 TCP 连接持续轮询输入电平和温度；跨读取配置/扫描/交换保持连接不重建。"""
        def __init__(self, conn, interval):
            self.conn = conn
            self.interval = interval
            self.value = None
            self.temperature_c = None
            self.stop = threading.Event()
            self.sock = None
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

        def close(self):
            self.stop.set()
            sock = self.sock
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            if self.thread.is_alive():
                self.thread.join(timeout=1.2)

        def _loop(self):
            conn = self.conn
            poll_interval = self.interval
            sock = None
            while not self.stop.is_set():
                if state.get("scanning") or state.get("swapping") or state.get("writing"):
                    self.stop.wait(0.08)
                    continue
                if sock is None:
                    try:
                        ip, port, scope = conn
                        if ":" in ip:
                            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                            sock.settimeout(0.6)
                            sock.connect((ip, port, 0, scope or 0))
                        else:
                            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                            sock.settimeout(0.6)
                            sock.connect((ip, port))
                        sock.settimeout(0.5)
                        if self.stop.is_set():
                            break
                        self.sock = sock
                    except Exception:
                        if sock is not None:
                            try:
                                sock.close()
                            except Exception:
                                pass
                        sock = None
                        self.stop.wait(0.5)
                        continue
                t0 = time.time()
                try:
                    sock.sendall(b'{"m":{"audio":null},"device":{"temperature":null}}\r\n')
                    buf = b""
                    while b"\r\n" not in buf:
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError("closed")
                        buf += chunk
                    txt = buf.split(b"\r\n", 1)[0].decode("utf-8", "replace").strip()
                    audio_val, temp_k = _parse_meter_and_temperature(txt)
                    self.value = audio_val
                    self.temperature_c = (temp_k - 273.15) if temp_k is not None else None
                except Exception:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    if self.sock is sock:
                        self.sock = None
                    sock = None
                    if not self.stop.is_set():
                        self.stop.wait(0.25)
                    continue
                el = time.time() - t0
                if el < poll_interval:
                    self.stop.wait(poll_interval - el)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                if self.sock is sock:
                    self.sock = None

    def get_meter_feed(conn):
        with state["meter_lock"]:
            feed = state["meter_feeds"].get(conn)
            if feed is None or not feed.thread.is_alive():
                feed = MeterFeed(conn, METER_POLL_LEFT)
                state["meter_feeds"][conn] = feed
            return feed

    # ---------------- top bar ----------------
    top = tk.Frame(root, bg="#16202c", height=58)
    top.pack(fill="x")
    tk.Label(top, text="Neumann 控制台", bg="#16202c", fg="#ffffff",
             font=("Microsoft YaHei UI", 14, "bold")).pack(side="left", padx=(16, 16), pady=10)

    tk.Label(top, text="网口", bg="#16202c", fg="#c7d3e0",
             font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(16, 6))
    iface_var = tk.StringVar(value="自动（全部可用网口）")
    iface_box = ttk.Combobox(top, textvariable=iface_var, state="readonly",
                             width=44, font=("Microsoft YaHei UI", 9))
    iface_box.pack(side="left", pady=12)

    scan_btn = tk.Button(top, text="扫描音箱", font=("Microsoft YaHei UI", 10, "bold"),
                         bg=ACCENT, fg="#ffffff", activebackground="#0a56a3",
                         activeforeground="#ffffff", relief="flat", bd=0,
                         padx=16, pady=6, cursor="hand2")
    scan_btn.pack(side="left", padx=(10, 0), pady=10)
    status_top = tk.Label(top, text="就绪", bg="#16202c", fg="#8fa3b8",
                          font=("Microsoft YaHei UI", 12, "bold"))
    status_top.pack(side="left", padx=16)

    def show_about():
        from tkinter import messagebox
        messagebox.showinfo(
            "关于",
            "Neumann 控制台\n\n"
            "作者：银盐卤化540\n"
            "2027.01.02    V1.3\n\n"
            "当前仅测试了部分型号，其余型号尚待验证。",
            parent=root)

    tk.Button(top, text="关于", command=show_about, font=("Microsoft YaHei UI", 9),
              relief="flat", bd=0, bg="#26384e", fg="#ffffff",
              activebackground="#36506d", activeforeground="#ffffff",
              padx=14, pady=4, cursor="hand2").pack(side="right", padx=16)
    tk.Button(top, text="交换左右", command=lambda: swap_left_right(), font=("Microsoft YaHei UI", 9),
              relief="flat", bd=0, bg="#26384e", fg="#ffffff",
              activebackground="#36506d", activeforeground="#ffffff",
              padx=14, pady=4, cursor="hand2").pack(side="right", padx=(0, 4))
    rew_btn = tk.Button(top, text="使用REW测量", command=lambda: use_rew_for_measurement(),
                        font=("Microsoft YaHei UI", 9), relief="flat", bd=0,
                        bg="#26384e", fg="#ffffff", activebackground="#36506d",
                        activeforeground="#ffffff", padx=14, pady=4, cursor="hand2")
    rew_btn.pack(side="right", padx=(0, 4))

    # ---------------- device panels ----------------
    mid = tk.Frame(root, bg=BG)
    mid.pack(fill="x", padx=12, pady=(10, 6))
    mid.grid_columnconfigure(0, weight=1, uniform="p")
    mid.grid_columnconfigure(1, weight=1, uniform="p")
    mid.grid_rowconfigure(0, weight=1)

    class Panel:
        def __init__(self, col, side_label):
            self.side_label = side_label
            self._meter_interval = METER_POLL_LEFT if col == 0 else METER_POLL_RIGHT
            self.dev = None
            self.display_name = side_label
            self.snapshot_eq = None
            self.gain_arr = [0.0] * 10
            self.flash_on = False
            self.flash_job = None
            self.dirty = False
            self.model = [dict(enabled=False, frequency=1000.0, q=1.0, boost=0.0) for _ in range(10)]
            self.eq_green = [False] * 10
            self.vars = []
            self.entries = []

            self.frame = tk.Frame(mid, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            self.frame.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 6 if col == 0 else 0))
            self.frame.grid_columnconfigure(0, weight=1)

            self._blink_job = None
            self._status_blink = False

            head = tk.Frame(self.frame, bg=CARD)
            head.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 2))
            self.title = tk.Label(head, text=side_label, bg=CARD, fg=INK,
                                  font=("Microsoft YaHei UI", 12, "bold"))
            self.title.pack(side="left")
            self.model_lbl = tk.Label(head, text="", bg=CARD, fg=ACCENT,
                                      font=("Microsoft YaHei UI", 14, "bold"))
            self.model_lbl.pack(side="left", padx=(10, 0))
            self.dirty_lbl = tk.Label(head, text="", bg=CARD, fg=WARN,
                                      font=("Microsoft YaHei UI", 11, "bold"))
            self.dirty_lbl.pack(side="right")

            self.info1 = tk.Label(self.frame, text="等待扫描…", bg=CARD, fg=MUTED,
                                  font=("Microsoft YaHei UI", 9), anchor="w", justify="left")
            self.info1.grid(row=1, column=0, sticky="ew", padx=12)
            # ---------- 输出与处理参数（仅本地预览，不写入） ----------
            self.snap_params = None
            self.local = {"level": 75.0, "delay": 0.0, "phase_correction": True, "phase_invert": True}
            self.logo_val = 54
            self.logo_saved = 54
            self.var_level = tk.StringVar()
            self.var_delay = tk.StringVar()
            self.var_phcorr = tk.BooleanVar(value=False)
            self.var_phinv = tk.BooleanVar(value=False)
            self.var_logo = tk.StringVar()
            self.param_widgets = []
            self._meter_stop = None
            self._meter_db = None
            self._meter_disp = -90.0
            self._meter_peak = -90.0
            self._meter_peak_hold = 0
            self._meter_dbu_offset = None
            self._meter_txt = None
            self.standby_enabled = False
            self.standby_time = STANDBY_TIME_DEFAULT
            self.standby_level = STANDBY_LEVEL_DEFAULT
            self.standby_time_saved = STANDBY_TIME_DEFAULT
            self.standby_level_saved = STANDBY_LEVEL_DEFAULT
            self.var_stby_time = tk.StringVar(value=str(STANDBY_TIME_DEFAULT))
            self.var_stby_level = tk.StringVar(value=str(STANDBY_LEVEL_DEFAULT))
            self.standby_widgets = []
            self.standby_labels = []
            self.standby_entries = []
            self.standby_buttons = []

            # ---------- 实时输入电平表（SSC /m/audio） + 换算后的 dBu / 电压 ----------
            mwrap = tk.Frame(self.frame, bg=CARD)
            mwrap.grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 2))
            mrow = tk.Frame(mwrap, bg=CARD)
            mrow.pack(fill="x")
            tk.Label(mrow, text="输入电平", bg=CARD, fg=INK,
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
            self.meter_canvas = tk.Canvas(mrow, width=190, height=16, bg=CARD,
                                          highlightthickness=0, bd=0)
            self.meter_canvas.pack(side="left", padx=(8, 8))
            mc = self.meter_canvas
            mc.create_rectangle(0, 0, 190, 16, fill="#e6edf5", outline="")
            for db in (-80, -60, -40, -20):
                tx = int((db - METER_FLOOR_DB) / METER_SPAN_DB * 190)
                mc.create_line(tx, 0, tx, 16, fill="#ccd7e4")
            self.meter_val_lbl = tk.Label(mrow, text="—", bg=CARD, fg=MUTED, width=8,
                                          anchor="w", font=("Consolas", 10, "bold"))
            self.meter_val_lbl.pack(side="left")
            tk.Label(mrow, text="dBFS", bg=CARD, fg=MUTED,
                     font=("Microsoft YaHei UI", 8)).pack(side="left")
            self.meter_volt_lbl = tk.Label(mrow, text="", bg=CARD, fg=INK, width=34,
                                           font=("Consolas", 9), anchor="w")
            self.meter_volt_lbl.pack(side="left", padx=(10, 0))
            temp_row = tk.Frame(mwrap, bg=CARD)
            temp_row.pack(fill="x", pady=(1, 0))
            self.meter_temp_lbl = tk.Label(temp_row, text="音箱温度：—", bg=CARD, fg=MUTED,
                                           font=("Microsoft YaHei UI", 9), anchor="w")
            self.meter_temp_lbl.pack(side="left")
            self._meter_temp_text = None
            # 电平表无响应提示：默认隐藏，仅在读数为 −∞ 时显示
            self.meter_warn_row = tk.Frame(mwrap, bg=CARD)
            tk.Label(self.meter_warn_row, text="电平表无响应，重启音箱可恢复", bg=CARD,
                     fg="#d32f2f", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
            help_btn = tk.Canvas(self.meter_warn_row, width=18, height=18, bg=CARD,
                                 highlightthickness=0, bd=0, cursor="hand2")
            help_btn.create_oval(1, 1, 17, 17, fill="#fde8e8", outline="#d32f2f")
            help_btn.create_text(9, 9, text="?", fill="#d32f2f",
                                 font=("Microsoft YaHei UI", 9, "bold"))
            help_btn.pack(side="left", padx=(5, 0))
            help_btn.bind("<Button-1>", lambda e: self.show_meter_bug_help())
            self._meter_warn_visible = False

            # ---------- 自动待机时间 / 触发电平（暂存后随写入生效） ----------
            srow = tk.Frame(mwrap, bg=CARD)
            srow.pack(fill="x", pady=(4, 0))
            self.standby_row = srow
            self.standby_badge = tk.Label(srow, text="自动待机 —", bg="#eef1f5", fg=MUTED,
                                          font=("Microsoft YaHei UI", 8, "bold"), padx=6, pady=1)
            self.standby_badge.pack(side="left")

            def standby_group(parent, label, var, kind, unit, width=4):
                lbl = tk.Label(parent, text=label, bg=CARD, fg=MUTED,
                               font=("Microsoft YaHei UI", 9))
                lbl.pack(side="left", padx=(10, 2))
                bm = tk.Button(parent, text="−", width=2, relief="flat", bd=0, bg="#eef1f5",
                               fg="#9aa6b5", activebackground="#d3e1f5", cursor="hand2",
                               font=("Microsoft YaHei UI", 9, "bold"),
                               disabledforeground="#9aa6b5")
                bm.pack(side="left")
                bind_hold(bm, lambda k=kind: self.step_standby(k, -1))
                ent = tk.Entry(parent, textvariable=var, width=width, justify="center",
                               relief="solid", bd=1, highlightthickness=0,
                               font=("Consolas", 10), disabledbackground="#f1f3f6",
                               disabledforeground="#9aa6b5")
                ent.pack(side="left", padx=2)
                bp = tk.Button(parent, text="+", width=2, relief="flat", bd=0, bg="#eef1f5",
                               fg="#9aa6b5", activebackground="#d3e1f5", cursor="hand2",
                               font=("Microsoft YaHei UI", 9, "bold"),
                               disabledforeground="#9aa6b5")
                bp.pack(side="left")
                bind_hold(bp, lambda k=kind: self.step_standby(k, +1))
                ulbl = tk.Label(parent, text=unit, bg=CARD, fg=MUTED,
                                font=("Microsoft YaHei UI", 8))
                ulbl.pack(side="left", padx=(2, 0))
                ent.bind("<FocusOut>", lambda e, k=kind: self.commit_standby(k))
                ent.bind("<Return>", lambda e, k=kind: self.commit_standby(k))
                self.standby_widgets += [bm, ent, bp]
                self.standby_labels += [lbl, ulbl]
                self.standby_entries.append(ent)
                self.standby_buttons += [bm, bp]

            standby_group(srow, "待机时间", self.var_stby_time, "time", "min")
            standby_group(srow, "触发电平", self.var_stby_level, "level", "dBu")

            prow = tk.Frame(self.frame, bg=CARD)
            prow.grid(row=3, column=0, sticky="ew", padx=12, pady=(2, 1))

            def small_group(parent, label, var, kind):
                tk.Label(parent, text=label, bg=CARD, fg=INK,
                         font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 2))
                bm = tk.Button(parent, text="−", width=2, relief="flat", bd=0, bg="#e7eef8",
                               fg=INK, activebackground="#d3e1f5", cursor="hand2",
                               font=("Microsoft YaHei UI", 9, "bold"))
                bm.pack(side="left")
                bind_hold(bm, lambda k=kind: self.step_param(k, -1))
                ent = tk.Entry(parent, textvariable=var, width=6, justify="center",
                               relief="solid", bd=1, highlightthickness=0,
                               font=("Consolas", 10))
                ent.pack(side="left", padx=2)
                bp = tk.Button(parent, text="+", width=2, relief="flat", bd=0, bg="#e7eef8",
                               fg=INK, activebackground="#d3e1f5", cursor="hand2",
                               font=("Microsoft YaHei UI", 9, "bold"))
                bp.pack(side="left")
                bind_hold(bp, lambda k=kind: self.step_param(k, +1))
                ent.bind("<FocusOut>", lambda e, k=kind: self.commit_param(k))
                ent.bind("<Return>", lambda e, k=kind: self.commit_param(k))
                ent.bind("<KeyRelease>", lambda e: update_preview())
                self.param_widgets += [bm, ent, bp]
                return ent

            small_group(prow, "输出电平 (dB)", self.var_level, "level")
            tk.Frame(prow, bg=CARD, width=10).pack(side="left")
            small_group(prow, "延时 (ms)", self.var_delay, "delay")
            tk.Frame(prow, bg=CARD, width=10).pack(side="left")
            cb1 = tk.Checkbutton(prow, text="相位校正", variable=self.var_phcorr, bg=CARD,
                                 activebackground=CARD, selectcolor="#ffffff", highlightthickness=0,
                                 bd=0, font=("Microsoft YaHei UI", 9), fg=INK,
                                 command=self.on_param_toggle)
            cb1.pack(side="left", padx=(0, 8))
            cb2 = tk.Checkbutton(prow, text="输入反相", variable=self.var_phinv, bg=CARD,
                                 activebackground=CARD, selectcolor="#ffffff", highlightthickness=0,
                                 bd=0, font=("Microsoft YaHei UI", 9), fg=INK,
                                 command=self.on_param_toggle)
            cb2.pack(side="left")
            self.param_widgets += [cb1, cb2]
            tk.Label(prow, text="（随“写入此音箱”写入 DSP）", bg=CARD, fg=MUTED,
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(6, 0))

            # ---------- Logo 亮度：只保留横条 + 即时生效（同一行） ----------
            lrow = tk.Frame(self.frame, bg=CARD)
            lrow.grid(row=4, column=0, sticky="ew", padx=12, pady=(1, 5))
            tk.Label(lrow, text="Logo 亮度", bg=CARD, fg=INK,
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(0, 8))
            self.var_logo = tk.StringVar()
            self.logo_scale = tk.Scale(lrow, from_=0, to=100, orient="horizontal",
                                       resolution=1, length=330, width=14, sliderlength=24, bg=CARD,
                                       troughcolor="#dfe7f1", highlightthickness=0, bd=0,
                                       showvalue=0, command=self.on_logo_slide)
            self.logo_scale.pack(side="left")
            self.logo_scale.bind("<ButtonRelease-1>", lambda e: self.apply_logo(self.logo_val))
            self.logo_entry = tk.Entry(lrow, textvariable=self.var_logo, width=4, justify="center",
                                       relief="solid", bd=1, highlightthickness=0,
                                       font=("Consolas", 11, "bold"))
            self.logo_entry.pack(side="left", padx=(8, 0))
            self.logo_entry.bind("<Return>", lambda e: self.commit_logo())
            self.logo_entry.bind("<FocusOut>", lambda e: self.commit_logo())
            tk.Label(lrow, text="即时生效", bg="#e6f4ea", fg=OK,
                     font=("Microsoft YaHei UI", 8, "bold"), padx=6, pady=1).pack(side="left", padx=(10, 0))

            def init_eq_grid(f):
                f.grid_columnconfigure(0, minsize=36)
                f.grid_columnconfigure(1, minsize=56)
                for c in (2, 3, 4):
                    f.grid_columnconfigure(c, weight=1, uniform="eq")

            # header row
            hdr = tk.Frame(self.frame, bg="#eef2f7")
            hdr.grid(row=5, column=0, sticky="ew", padx=12)
            init_eq_grid(hdr)
            for i, txt in enumerate(["#", "启用", "频率 (Hz)", "Q 值", "增益 (dB)"]):
                tk.Label(hdr, text=txt, bg="#eef2f7", fg=INK,
                         font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=i, padx=2, pady=4, sticky="ew")

            # 允许范围提示行（对应在 频率 / Q 值 / 增益 表头下方）
            rng = tk.Frame(self.frame, bg=CARD)
            rng.grid(row=6, column=0, sticky="ew", padx=12, pady=(0, 2))
            init_eq_grid(rng)
            ranges = [
                (2, "允许 %g – %g" % LIMITS["frequency"]),
                (3, "允许 %g – %g" % LIMITS["q"]),
                (4, "允许 %+g – %+g" % LIMITS["boost"]),
            ]
            for col, txt in ranges:
                tk.Label(rng, text=txt, bg=CARD, fg=MUTED,
                         font=("Microsoft YaHei UI", 8)).grid(row=0, column=col, padx=2, pady=1, sticky="ew")

            for i in range(10):
                row = tk.Frame(self.frame, bg=CARD)
                row.grid(row=7 + i, column=0, sticky="ew", padx=12, pady=1)
                init_eq_grid(row)
                tk.Label(row, text=str(i + 1), bg=CARD, fg=MUTED,
                         font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, padx=2, sticky="ew")
                en_var = tk.BooleanVar(value=False)
                en = tk.Checkbutton(row, variable=en_var, bg=CARD, activebackground=CARD,
                                    selectcolor="#ffffff", highlightthickness=0, bd=0,
                                    command=lambda idx=i: self.on_edit(idx, "enabled"))
                en.grid(row=0, column=1, padx=2)

                def param_group(parent, col, kind, idx, width=7):
                    f = tk.Frame(parent, bg=CARD)
                    f.grid(row=0, column=col, padx=2, pady=1)
                    minus = tk.Button(f, text="−", width=2, relief="flat", bd=0, bg="#e7eef8",
                                      fg=INK, activebackground="#d3e1f5", cursor="hand2",
                                      font=("Microsoft YaHei UI", 9, "bold"))
                    minus.pack(side="left")
                    bind_hold(minus, lambda k=kind, j=idx: self.step(j, k, -1))
                    var = tk.StringVar()
                    ent = tk.Entry(f, textvariable=var, width=width, justify="center",
                                   relief="solid", bd=1, highlightthickness=0,
                                   font=("Consolas", 10))
                    ent.pack(side="left", padx=2)
                    ent.bind("<KeyRelease>", lambda e: update_preview())
                    plus = tk.Button(f, text="+", width=2, relief="flat", bd=0, bg="#e7eef8",
                                     fg=INK, activebackground="#d3e1f5", cursor="hand2",
                                     font=("Microsoft YaHei UI", 9, "bold"))
                    plus.pack(side="left")
                    bind_hold(plus, lambda k=kind, j=idx: self.step(j, k, +1))
                    return var, ent

                fvar, fent = param_group(row, 2, "frequency", i)
                qvar, qent = param_group(row, 3, "q", i)
                gvar, gent = param_group(row, 4, "boost", i)
                self.vars.append({"enabled": en_var, "frequency": fvar, "q": qvar, "boost": gvar})
                self.entries.append({"frequency": fent, "q": qent, "boost": gent})
                for kind, ent in (("frequency", fent), ("q", qent), ("boost", gent)):
                    ent.bind("<FocusOut>", lambda e, idx=i, k=kind: self.commit_entry(idx, k))
                    ent.bind("<Return>", lambda e, idx=i, k=kind: self.commit_entry(idx, k))

            btns = tk.Frame(self.frame, bg=CARD)
            btns.grid(row=17, column=0, sticky="ew", padx=12, pady=(8, 4))
            self.read_btn = tk.Button(btns, text="读取配置", font=("Microsoft YaHei UI", 9),
                                      relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=10, pady=4,
                                      cursor="hand2", command=self.reload_single)
            self.read_btn.pack(side="left")
            self.reset_btn = tk.Button(btns, text="还原默认值", font=("Microsoft YaHei UI", 9),
                                       relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=10, pady=4,
                                       cursor="hand2", command=self.reset_default)
            self.reset_btn.pack(side="left", padx=6)
            self.flash_btn = tk.Button(btns, text="闪灯识别", font=("Microsoft YaHei UI", 9),
                                       relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=10, pady=4,
                                       cursor="hand2", command=self.toggle_flash)
            self.flash_btn.pack(side="left", padx=6)
            self.write_btn = tk.Button(btns, text="写入此音箱",
                                       font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0,
                                       bg="#0a66c2", fg="#ffffff", activebackground="#0a56a3",
                                       activeforeground="#ffffff", padx=10, pady=4,
                                       cursor="hand2", command=self.write_all)
            self.write_btn.pack(side="left", padx=6)
            self.write_all_btn = tk.Button(btns, text="写入全部音箱",
                                           font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0,
                                           bg="#0a66c2", fg="#ffffff", activebackground="#0a56a3",
                                           activeforeground="#ffffff", padx=10, pady=4,
                                           cursor="hand2", command=self.write_everywhere)
            self.write_all_btn.pack(side="left", padx=6)

            preset_bar = tk.Frame(self.frame, bg=CARD)
            preset_bar.grid(row=18, column=0, sticky="ew", padx=12, pady=(0, 6))
            self.rew_eq_btn = tk.Button(preset_bar, text="从REW获取EQ", font=("Microsoft YaHei UI", 9),
                                        relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=8, pady=3,
                                        cursor="hand2", command=self.import_eq_from_rew)
            self.rew_eq_btn.pack(side="left")
            self.export_btn = tk.Button(preset_bar, text="导出 EQ", font=("Microsoft YaHei UI", 9),
                                        relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=8, pady=3,
                                        cursor="hand2", command=self.export_eq_preset)
            self.export_btn.pack(side="left", padx=(6, 0))
            self.import_btn = tk.Button(preset_bar, text="导入 EQ", font=("Microsoft YaHei UI", 9),
                                        relief="flat", bd=0, bg="#e7eef8", fg=INK, padx=8, pady=3,
                                        cursor="hand2", command=self.import_eq_preset)
            self.import_btn.pack(side="left", padx=(6, 0))
            self.preset_lbl = tk.Label(preset_bar, text="", bg=CARD, fg=MUTED,
                                       font=("Microsoft YaHei UI", 8), anchor="w")
            self.preset_lbl.pack(side="left", padx=(8, 0))

            for i in range(10):
                self.refresh_row(i)
                self.set_row_state(i, False)
            self._loading_logo = True
            try:
                self.refresh_params()
            finally:
                self._loading_logo = False
            self.set_param_state(False)

        def refresh_row(self, i):
            m = self.model[i]
            v = self.vars[i]
            v["enabled"].set(m["enabled"])
            v["frequency"].set(fmt_num(m["frequency"], 1))
            v["q"].set(fmt_num(m["q"], 2))
            v["boost"].set(fmt_num(m["boost"], 1))
            green = bool(getattr(self, "eq_green", [False] * 10)[i])
            fg = OK if green else INK
            for kind in ("frequency", "q", "boost"):
                try:
                    self.entries[i][kind].configure(fg=fg)
                except Exception:
                    pass

        def set_row_state(self, i, enabled_rows):
            st = "normal" if enabled_rows else "disabled"
            for k in ("frequency", "q", "boost"):
                self.entries[i][k].configure(state=st)

        def on_edit(self, i, kind):
            if kind == "enabled":
                self.model[i]["enabled"] = bool(self.vars[i]["enabled"].get())
                self.mark_dirty()

        def commit_entry(self, i, kind):
            if self.dev is None:
                return
            raw = self.vars[i][kind].get().strip().replace(",", ".")
            try:
                val = float(raw)
            except ValueError:
                self.refresh_row(i)
                return
            if kind == "frequency":
                val = round(min(LIMITS["frequency"][1], max(LIMITS["frequency"][0], val)), 1)
            elif kind == "q":
                val = round(min(16.0, max(0.1, val)), 2)
            else:
                val = round(min(LIMITS["boost"][1], max(LIMITS["boost"][0], val)), 2)
            self.model[i][kind] = val
            self.refresh_row(i)
            self.mark_dirty()

        def step(self, i, kind, sign):
            if self.dev is None:
                return
            if kind == "frequency":
                val = round(self.model[i]["frequency"] + sign * 0.5, 1)
                val = min(LIMITS["frequency"][1], max(LIMITS["frequency"][0], val))
            elif kind == "q":
                val = round(self.model[i]["q"] + sign * 0.1, 2)
                val = min(LIMITS["q"][1], max(LIMITS["q"][0], val))
            else:
                val = round(self.model[i]["boost"] + sign * 0.1, 1)
                val = min(LIMITS["boost"][1], max(LIMITS["boost"][0], val))
            self.model[i][kind] = val
            self.refresh_row(i)
            self.mark_dirty()

        def set_status(self, text, ok=True, blink=False):
            if self._blink_job is not None:
                try:
                    root.after_cancel(self._blink_job)
                except Exception:
                    pass
                self._blink_job = None
            self._status_blink = bool(blink)
            self._status_on = True
            fg = OK if ok else "#c62828"
            self.dirty_lbl.configure(text=text, fg=fg)
            if blink:
                self._blink_tick()

        def _blink_tick(self):
            if not self._status_blink:
                return
            self._status_on = not self._status_on
            self.dirty_lbl.configure(fg=("#d32f2f" if self._status_on else "#ffb3b3"))
            self._blink_job = root.after(250, self._blink_tick)

        def mark_dirty(self):
            self.dirty = True
            self.set_status("● 本地已修改（未写入 DSP）", True)
            try:
                update_preview()
            except Exception:
                pass

        # ---------- 参数控件（输出电平 / 延时 / 相位校正 / 输入反相） ----------
        def refresh_params(self):
            self.var_level.set(fmt_num(self.local["level"], 1))
            self.var_delay.set("%d" % int(round(self.local["delay"])))
            self.var_phcorr.set(bool(self.local["phase_correction"]))
            self.var_phinv.set(bool(self.local["phase_invert"]))
            self.var_logo.set(str(int(self.logo_val)))
            # 注意：tk.Scale 在 disabled 状态下会忽略 set()，必须先临时启用再设置
            try:
                old_state = str(self.logo_scale.cget("state"))
                if old_state == "disabled":
                    self.logo_scale.configure(state="normal")
                self.logo_scale.set(int(self.logo_val))
                if old_state == "disabled":
                    self.logo_scale.configure(state="disabled")
            except Exception:
                pass

        def set_param_state(self, on):
            st = "normal" if on else "disabled"
            for w in self.param_widgets:
                try:
                    w.configure(state=st)
                except Exception:
                    pass
            for w in (self.logo_scale, self.logo_entry, self.write_btn, self.flash_btn, self.write_all_btn):
                try:
                    w.configure(state=st)
                except Exception:
                    pass
            try:
                self._refresh_standby_style()
            except Exception:
                pass

        def step_param(self, kind, sign):
            if self.dev is None:
                return
            if kind == "level":
                val = round(self.local["level"] + sign * 0.5, 1)
                val = min(LIMITS["level"][1], max(LIMITS["level"][0], val))
            else:
                val = int(round(self.local["delay"])) + sign
                val = min(100, max(0, val))
            self.local[kind] = float(val)
            self.refresh_params()
            self.mark_dirty()

        def commit_param(self, kind):
            if self.dev is None:
                return
            raw = self.var_level.get() if kind == "level" else self.var_delay.get()
            raw = raw.strip().replace(",", ".")
            try:
                val = float(raw)
            except ValueError:
                self.refresh_params()
                return
            if kind == "level":
                val = round(min(LIMITS["level"][1], max(LIMITS["level"][0], val)), 1)
            else:
                val = int(round(min(100.0, max(0.0, val))))
            self.local[kind] = float(val)
            self.refresh_params()
            self.mark_dirty()

        def on_param_toggle(self):
            if self.dev is None:
                return
            self.local["phase_correction"] = bool(self.var_phcorr.get())
            self.local["phase_invert"] = bool(self.var_phinv.get())
            self.mark_dirty()

        # ---------- Logo 亮度：横条即时写入设备 ----------
        def on_logo_slide(self, v):
            """拖动滑块时只更新显示值/数字，松开鼠标后才写入。"""
            if self.dev is None:
                return
            try:
                self.logo_val = int(float(v))
            except Exception:
                self.logo_val = self.logo_saved
            self.var_logo.set(str(int(self.logo_val)))

        def commit_logo(self):
            """输入框填写 0–100 的 Logo 亮度后回车/失焦即写入。"""
            if self.dev is None:
                return
            raw = self.var_logo.get().strip()
            try:
                val = int(round(float(raw)))
            except ValueError:
                self.refresh_params()
                return
            val = min(100, max(0, val))
            self.apply_logo(val)

        def apply_logo(self, value):
            """将 Logo 亮度写入设备并回读校验；失败则回滚显示为设备当前值。"""
            if self.dev is None:
                return
            value = min(100, max(0, int(value)))
            self.logo_val = value
            self.var_logo.set(str(value))
            try:
                self.logo_scale.set(value)
            except Exception:
                pass
            if value == self.logo_saved:
                return
            conn = self.dev["conn"]
            try:
                ssc_write_immediate(conn, "/ui/logo/brightness", value)
                rb = ssc_query(conn, "/ui/logo/brightness")
                if int(rb) != value:
                    raise RuntimeError("回读为 %s，与写入值不一致" % (rb,))
                self.logo_saved = value
                log("✔ Logo 亮度已写入并生效：%d → 回读 %s" % (value, rb), "ok")
            except Exception as e:
                log("⚠ Logo 亮度写入失败：%s" % e, "err")
                try:
                    rb = int(ssc_query(conn, "/ui/logo/brightness"))
                    self.logo_val = rb
                    self.logo_saved = rb
                    self.logo_scale.set(rb)
                except Exception:
                    pass

        # ---------- 自动待机时间 / 触发电平（即时写入 + 保存 + 回读校验） ----------
        def refresh_standby(self):
            self.var_stby_time.set(str(int(self.standby_time)))
            self.var_stby_level.set(str(int(round(self.standby_level))))

        def _refresh_standby_style(self):
            on = self.dev is not None and bool(self.standby_enabled)
            if self.dev is None:
                self.standby_badge.configure(text="自动待机 —", bg="#eef1f5", fg=MUTED)
            elif on:
                self.standby_badge.configure(text="自动待机 开", bg="#e6f4ea", fg=OK)
            else:
                self.standby_badge.configure(text="自动待机 关", bg="#eef1f5", fg=MUTED)
            st = "normal" if on else "disabled"
            fg = INK if on else "#9aa6b5"
            for w in self.standby_widgets:
                try:
                    w.configure(state=st)
                except Exception:
                    pass
            for lbl in self.standby_labels:
                lbl.configure(fg=fg)
            for ent in self.standby_entries:
                ent.configure(bg="#ffffff" if on else "#f1f3f6", fg=fg,
                              disabledbackground="#f1f3f6", disabledforeground="#9aa6b5")
            for btn in self.standby_buttons:
                btn.configure(bg="#e7eef8" if on else "#eef1f5", fg=fg,
                              activebackground="#d3e1f5" if on else "#eef1f5",
                              disabledforeground="#9aa6b5")

        def _draw_threshold_marker(self, c=None, W=190, H=16):
            """在电平表上画出待机触发电平位置（dBu → 对应 dBFS 刻度）；仅图形指示，不可拖动。"""
            if c is None:
                c = getattr(self, "meter_canvas", None)
            if c is None:
                return
            c.delete("thr")
            if self.dev is None:
                return
            off = self._meter_dbu_offset
            offset = float(off) if off is not None else 0.0
            db_fs = float(self.standby_level) - offset
            frac = (db_fs - METER_FLOOR_DB) / METER_SPAN_DB
            x = int(max(0.0, min(1.0, frac)) * W)
            color = "#d32f2f" if self.standby_enabled else "#b0bac7"
            c.create_line(x, 0, x, H, fill=color, width=2, tags="thr")
            c.create_polygon(x - 4, 0, x + 4, 0, x, 5, fill=color, outline="", tags="thr")

        def step_standby(self, kind, sign):
            if self.dev is None or not self.standby_enabled:
                return
            if kind == "time":
                lo, hi = LIMITS["standby_time"]
                self.standby_time = max(lo, min(hi, int(round(self.standby_time)) + sign))
            else:
                lo, hi = LIMITS["standby_level"]
                self.standby_level = max(lo, min(hi, int(round(self.standby_level)) + sign))
            self.refresh_standby()
            self._draw_threshold_marker()
            self.mark_dirty()

        def commit_standby(self, kind):
            if self.dev is None or not self.standby_enabled:
                self.refresh_standby()
                return
            var = self.var_stby_time if kind == "time" else self.var_stby_level
            try:
                val = float(var.get().strip().replace(",", "."))
            except ValueError:
                self.refresh_standby()
                return
            if kind == "time":
                lo, hi = LIMITS["standby_time"]
                self.standby_time = int(round(min(hi, max(lo, val))))
            else:
                lo, hi = LIMITS["standby_level"]
                self.standby_level = int(round(min(hi, max(lo, val))))
            self.refresh_standby()
            self._draw_threshold_marker()
            self.mark_dirty()

        # ---------- 闪灯识别 ----------
        def reset_flash_state(self, stop_device=False):
            if stop_device and self.flash_on and self.dev is not None:
                try:
                    ssc_write_immediate(self.dev["conn"], "/device/identify/logo", "")
                except Exception:
                    pass
            self.flash_on = False
            if self.flash_job is not None:
                try:
                    root.after_cancel(self.flash_job)
                except Exception:
                    pass
                self.flash_job = None
            try:
                self.flash_btn.configure(text="闪灯识别")
            except Exception:
                pass

        def toggle_flash(self):
            if self.dev is None:
                return
            if self.flash_on:
                self.stop_flash()
                return
            try:
                ssc_write_immediate(self.dev["conn"], "/device/identify/logo", "SETUP")
                self.flash_on = True
                self.flash_btn.configure(text="停止闪灯")
                self.set_status("正在闪灯识别…（8 秒后自动停止）", True)
                log("✔ %s 开始闪灯识别（SETUP，8 秒后自动停止）" % self.display_name, "ok")
                self.flash_job = root.after(8000, self.stop_flash)
            except Exception as e:
                self.set_status("闪灯失败：%s" % str(e)[:40], False)
                log("⚠ %s 闪灯失败：%s" % (self.display_name, e), "err")

        def stop_flash(self):
            if not self.flash_on:
                return
            self.reset_flash_state()
            if self.dev is None:
                return
            try:
                ssc_write_immediate(self.dev["conn"], "/device/identify/logo", "")
                log("✔ %s 停止闪灯" % self.display_name, "ok")
            except Exception as e:
                log("⚠ %s 停止闪灯失败：%s" % (self.display_name, e), "err")
            if self.dirty:
                self.set_status("● 本地已修改（未写入 DSP）", True)
            else:
                self.set_status("", True)

        # ---------- 写入 DSP（EQ + 参数 + 保存 + 回读校验） ----------
        def eq_payload(self):
            return {
                "enabled": [bool(b["enabled"]) for b in self.model],
                "frequency": [round(float(b["frequency"]), 3) for b in self.model],
                "q": [round(float(b["q"]), 3) for b in self.model],
                "boost": [round(float(b["boost"]), 3) for b in self.model],
                "gain": [round(float(x), 3) for x in self.gain_arr],
            }

        def verify_written(self, conn, payload, params):
            delay_i = int(round(params["delay"]))
            rb = float(ssc_query(conn, "/audio/out/level"))
            if abs(rb - round(float(params["level"]), 1)) > 0.051:
                raise RuntimeError("电平回读不一致：%s" % rb)
            rb = ssc_query(conn, "/audio/out/delay")
            if int(rb) != delay_i:
                raise RuntimeError("延时回读不一致：%s（期望 %d）" % (rb, delay_i))
            if bool(ssc_query(conn, "/audio/out/phase_correction")) != bool(params["phase_correction"]):
                raise RuntimeError("相位校正回读不一致")
            if bool(ssc_query(conn, "/audio/in/phase_invert")) != bool(params["phase_invert"]):
                raise RuntimeError("输入反相回读不一致")
            rb = ssc_query(conn, "/device/standby/auto_standby_time")
            if int(round(float(rb))) != int(round(self.standby_time)):
                raise RuntimeError("待机时间回读不一致：%s（期望 %d）" % (rb, int(round(self.standby_time))))
            rb = ssc_query(conn, "/device/standby/level")
            if int(round(float(rb))) != int(round(self.standby_level)):
                raise RuntimeError("待机触发电平回读不一致：%s（期望 %d）" % (rb, int(round(self.standby_level))))
            for key in ("enabled", "frequency", "q", "boost", "gain"):
                rb = ssc_query(conn, "/audio/out/equalizer/" + key)
                if not isinstance(rb, list) or len(rb) != 10:
                    raise RuntimeError("EQ %s 回读异常" % key)
                for i in range(10):
                    if key == "enabled":
                        if bool(rb[i]) != bool(payload[key][i]):
                            raise RuntimeError("EQ enabled 第 %d 段回读不一致" % (i + 1))
                    elif abs(float(rb[i]) - float(payload[key][i])) > 0.011:
                        raise RuntimeError("EQ %s 第 %d 段回读不一致：%s" % (key, i + 1, rb[i]))
                try:
                    root.update()
                except Exception:
                    pass

        def sync_from_entries(self):
            """把文本框里的当前内容解析并钳位写回模型（点击写入前必须调用）。"""
            for i in range(10):
                for kind in ("frequency", "q", "boost"):
                    raw = self.vars[i][kind].get().strip().replace(",", ".")
                    try:
                        val = float(raw)
                    except ValueError:
                        val = float(self.model[i][kind])
                    if kind == "frequency":
                        val = round(min(LIMITS["frequency"][1], max(LIMITS["frequency"][0], val)), 1)
                    elif kind == "q":
                        val = round(min(LIMITS["q"][1], max(LIMITS["q"][0], val)), 2)
                    else:
                        val = round(min(LIMITS["boost"][1], max(LIMITS["boost"][0], val)), 2)
                    self.model[i][kind] = val
                self.refresh_row(i)
            for kind, var, lo, hi, dec in (
                ("level", self.var_level, LIMITS["level"][0], LIMITS["level"][1], 1),
                ("delay", self.var_delay, LIMITS["delay"][0], LIMITS["delay"][1], 0),
            ):
                raw = var.get().strip().replace(",", ".")
                try:
                    val = float(raw)
                except ValueError:
                    val = float(self.local[kind])
                val = round(min(hi, max(lo, val)), dec) if dec else float(int(round(min(hi, max(lo, val)))))
                self.local[kind] = float(val)
            if self.dev is not None and self.standby_enabled:
                for kind, var, lo, hi, default, attr in (
                    ("standby_time", self.var_stby_time, LIMITS["standby_time"][0], LIMITS["standby_time"][1], self.standby_time, "standby_time"),
                    ("standby_level", self.var_stby_level, LIMITS["standby_level"][0], LIMITS["standby_level"][1], self.standby_level, "standby_level"),
                ):
                    raw = var.get().strip().replace(",", ".")
                    try:
                        val = float(raw)
                    except ValueError:
                        val = float(default)
                    setattr(self, attr, int(round(min(hi, max(lo, val)))))
                self.refresh_standby()
                self._draw_threshold_marker()
            self.refresh_params()

        def _entry_val(self, var, default, lo, hi, dec):
            raw = var.get().strip().replace(",", ".")
            try:
                val = float(raw)
            except ValueError:
                val = float(default)
            val = min(hi, max(lo, val))
            return round(val, dec) if dec else float(int(round(val)))

        def pending_changes(self):
            """返回本次写入实际会发生变化的参数（按文本框实时内容计算，未改动的不显示）。"""
            if self.dev is None or self.snapshot_eq is None or self.snap_params is None:
                return []
            se, sp = self.snapshot_eq, self.snap_params
            out = []
            lv = self._entry_val(self.var_level, self.local["level"], LIMITS["level"][0], LIMITS["level"][1], 1)
            if abs(lv - float(sp["level"])) > 1e-9:
                out.append("输出电平  %s → %s dB" % (fmt_num(sp["level"], 1), fmt_num(lv, 1)))
            dl = self._entry_val(self.var_delay, self.local["delay"], LIMITS["delay"][0], LIMITS["delay"][1], 0)
            if int(round(dl)) != int(round(sp["delay"])):
                out.append("延时  %d → %d ms" % (int(round(sp["delay"])), int(round(dl))))
            if bool(self.var_phcorr.get()) != bool(sp["phase_correction"]):
                out.append("相位校正  %s → %s" % ("开" if sp["phase_correction"] else "关",
                                                 "开" if self.var_phcorr.get() else "关"))
            if bool(self.var_phinv.get()) != bool(sp["phase_invert"]):
                out.append("输入反相  %s → %s" % ("开" if sp["phase_invert"] else "关",
                                                 "开" if self.var_phinv.get() else "关"))
            if self.standby_enabled:
                stv = int(round(self._entry_val(self.var_stby_time, self.standby_time,
                                                LIMITS["standby_time"][0], LIMITS["standby_time"][1], 0)))
                if stv != int(round(self.standby_time_saved)):
                    out.append("待机时间  %d → %d min" % (int(round(self.standby_time_saved)), stv))
                slv = int(round(self._entry_val(self.var_stby_level, self.standby_level,
                                                LIMITS["standby_level"][0], LIMITS["standby_level"][1], 0)))
                if slv != int(round(self.standby_level_saved)):
                    out.append("待机触发电平  %d → %d dBu" % (int(round(self.standby_level_saved)), slv))
            for i in range(10):
                parts = []
                en = bool(self.vars[i]["enabled"].get())
                if en != bool(se["enabled"][i]):
                    parts.append("启用 %s→%s" % ("关" if not se["enabled"][i] else "开", "开" if en else "关"))
                fq = self._entry_val(self.vars[i]["frequency"], self.model[i]["frequency"],
                                     LIMITS["frequency"][0], LIMITS["frequency"][1], 1)
                if abs(fq - float(se["frequency"][i])) > 1e-6:
                    parts.append("频率 %s→%s" % (fmt_num(se["frequency"][i], 1), fmt_num(fq, 1)))
                qv = self._entry_val(self.vars[i]["q"], self.model[i]["q"],
                                     LIMITS["q"][0], LIMITS["q"][1], 2)
                if abs(qv - float(se["q"][i])) > 1e-6:
                    parts.append("Q %s→%s" % (fmt_num(se["q"][i], 2), fmt_num(qv, 2)))
                bv = self._entry_val(self.vars[i]["boost"], self.model[i]["boost"],
                                     LIMITS["boost"][0], LIMITS["boost"][1], 1)
                if abs(bv - float(se["boost"][i])) > 1e-6:
                    parts.append("增益 %s→%s" % (fmt_num(se["boost"][i], 1), fmt_num(bv, 1)))
                if parts:
                    out.append("EQ %d：%s" % (i + 1, "，".join(parts)))
            return out

        def write_all(self):
            """带并发保护地执行单箱写入，并在写入期间禁用写入按钮。"""
            if self.dev is None:
                self.set_status("未连接设备，无法写入", False)
                return False
            if state.get("writing"):
                log("⚠ 正在写入中，请稍候…", "err")
                return False
            state["writing"] = True
            try:
                try:
                    self.write_btn.configure(state="disabled")
                    self.write_all_btn.configure(state="disabled")
                    self.flash_btn.configure(state="disabled")
                except Exception:
                    pass
                return self._write_all_impl()
            finally:
                state["writing"] = False
                try:
                    self.write_btn.configure(state="normal" if self.dev is not None else "disabled")
                    self.write_all_btn.configure(state="normal" if self.dev is not None else "disabled")
                    self.flash_btn.configure(state="normal" if self.dev is not None else "disabled")
                except Exception:
                    pass

        def _write_all_impl(self):
            """把本面板的 EQ 与参数（含文本框当前内容）写入对应音箱，保存并回读校验。"""
            if self.dev is None:
                self.set_status("未连接设备，无法写入", False)
                return False
            # 先读取文本框中的最新内容，再进行范围钳位
            self.sync_from_entries()
            conn = self.dev["conn"]
            for b in self.model:
                b["frequency"] = round(min(LIMITS["frequency"][1], max(LIMITS["frequency"][0], float(b["frequency"]))), 1)
                b["q"] = round(min(LIMITS["q"][1], max(LIMITS["q"][0], float(b["q"]))), 2)
                b["boost"] = round(min(LIMITS["boost"][1], max(LIMITS["boost"][0], float(b["boost"]))), 2)
            for i in range(10):
                self.refresh_row(i)
            payload = self.eq_payload()
            params = dict(self.local)
            params["delay"] = float(int(min(LIMITS["delay"][1], max(LIMITS["delay"][0], round(float(params["delay"]))))))
            params["level"] = round(min(LIMITS["level"][1], max(LIMITS["level"][0], float(params["level"]))), 1)
            self.local = dict(params)
            st_time = int(round(min(LIMITS["standby_time"][1], max(LIMITS["standby_time"][0], float(self.standby_time)))))
            st_level = int(round(min(LIMITS["standby_level"][1], max(LIMITS["standby_level"][0], float(self.standby_level)))))
            self.standby_time = st_time
            self.standby_level = st_level
            self.refresh_standby()
            self._draw_threshold_marker()
            self.refresh_params()
            # 写入前自动备份
            try:
                bpath = save_backup(self.dev, self.model, params, self.gain_arr)
                log("已备份写入前快照：%s" % bpath)
            except Exception as e:
                log("⚠ 备份快照失败（继续写入）：%s" % e, "err")
            self.set_status("正在写入…", False, blink=True)
            root.update_idletasks()
            try:
                writes = [
                    ("/audio/out/level", params["level"]),
                    ("/audio/out/delay", int(params["delay"])),
                    ("/audio/out/phase_correction", bool(params["phase_correction"])),
                    ("/audio/in/phase_invert", bool(params["phase_invert"])),
                    ("/audio/out/equalizer/enabled", payload["enabled"]),
                    ("/audio/out/equalizer/frequency", payload["frequency"]),
                    ("/audio/out/equalizer/q", payload["q"]),
                    ("/audio/out/equalizer/boost", payload["boost"]),
                    ("/audio/out/equalizer/gain", payload["gain"]),
                    ("/device/standby/auto_standby_time", st_time),
                    ("/device/standby/level", st_level),
                ]
                for path, val in writes:
                    ssc_write_immediate(conn, path, val)
                    log("SSC 写入 %s = %s" % (path, _short(val)))
                    try:
                        root.update()
                    except Exception:
                        pass
                sr = ssc_write_immediate(conn, "/device/save_settings", True)
                if sr is not True:
                    raise RuntimeError("save_settings 返回异常：%r" % (sr,))
                log("SSC 写入 /device/save_settings = true -> %s" % _short(sr))
                try:
                    root.update()
                except Exception:
                    pass
                self.verify_written(conn, payload, params)
                # 更新快照为已写入值
                self.snapshot_eq = {
                    "enabled": list(payload["enabled"]), "frequency": list(payload["frequency"]),
                    "q": list(payload["q"]), "boost": list(payload["boost"]),
                    "gain": list(payload["gain"]),
                    "type": (self.snapshot_eq or {}).get("type", ["PARAMETRIC"] * 10),
                }
                self.snap_params = dict(params)
                self.local = dict(params)
                self.standby_time_saved = st_time
                self.standby_level_saved = st_level
                try:
                    self.dev["cfg"]["/device/standby/auto_standby_time"] = st_time
                    self.dev["cfg"]["/device/standby/level"] = st_level
                except Exception:
                    pass
                self.dirty = False
                self.refresh_params()
                self.set_status("已写入并保存 ✓（回读校验通过）", True)
                log("✔ %s 写入完成：EQ + 参数 + 待机时间/触发电平已保存到设备，回读校验一致" % self.display_name, "ok")
                try:
                    update_preview()
                except Exception:
                    pass
                return True
            except Exception as e:
                rb_ok = self.rollback_after_failure(conn)
                note = "已回滚到写入前状态" if rb_ok else "回滚未完成，请点“读取配置”核对"
                self.set_status("写入失败：%s（%s）" % (str(e)[:26], note), False)
                log("⚠ %s 写入失败：%s；%s" % (self.display_name, e, note), "err")
                try:
                    update_preview()
                except Exception:
                    pass
                return False

        def write_everywhere(self):
            """把本音箱当前参数写入自己及其他全部在线音箱。"""
            if self.dev is None:
                log("⚠ 未连接设备，无法写入全部音箱", "err")
                return
            self.sync_from_entries()
            if not self.write_all():
                log("⚠ 写入全部音箱中止：源音箱（%s）写入失败" % self.display_name, "err")
                return
            for other in panels:
                if other is self:
                    continue
                if other.dev is None:
                    log("⚠ %s 不在线，已跳过" % other.display_name, "err")
                    continue
                other.copy_from(self)
                log("写入全部音箱：将 %s 的 EQ 与参数复制到 %s 并写入" % (self.display_name, other.display_name))
                if other.write_all():
                    log("✔ 写入全部音箱完成：%s 与 %s 已一致" % (self.display_name, other.display_name), "ok")
                else:
                    log("⚠ 写入全部音箱：%s 写入失败" % other.display_name, "err")

        def rollback_after_failure(self, conn):
            """写入中途失败时，把本音箱的 EQ 与参数恢复到写入前快照值并保存。"""
            if self.snap_params is None or self.snapshot_eq is None:
                return False
            sp = self.snap_params
            se = self.snapshot_eq
            try:
                ssc_write_immediate(conn, "/audio/out/level", round(float(sp["level"]), 1))
                ssc_write_immediate(conn, "/audio/out/delay", int(round(sp["delay"])))
                ssc_write_immediate(conn, "/audio/out/phase_correction", bool(sp["phase_correction"]))
                ssc_write_immediate(conn, "/audio/in/phase_invert", bool(sp["phase_invert"]))
                ssc_write_immediate(conn, "/audio/out/equalizer/enabled", [bool(x) for x in se["enabled"]])
                ssc_write_immediate(conn, "/audio/out/equalizer/frequency", [round(float(x), 3) for x in se["frequency"]])
                ssc_write_immediate(conn, "/audio/out/equalizer/q", [round(float(x), 3) for x in se["q"]])
                ssc_write_immediate(conn, "/audio/out/equalizer/boost", [round(float(x), 3) for x in se["boost"]])
                ssc_write_immediate(conn, "/audio/out/equalizer/gain", [round(float(x), 3) for x in self.gain_arr])
                ssc_write_immediate(conn, "/device/standby/auto_standby_time", int(round(self.standby_time_saved)))
                ssc_write_immediate(conn, "/device/standby/level", int(round(self.standby_level_saved)))
                try:
                    ssc_write_immediate(conn, "/device/save_settings", True)
                except Exception:
                    pass
                return True
            except Exception:
                return False

        def copy_from(self, src):
            """把另一只音箱的当前编辑模型（EQ + 参数）复制到本面板（不写设备）。"""
            self.model = [dict(enabled=b["enabled"], frequency=b["frequency"],
                               q=b["q"], boost=b["boost"]) for b in src.model]
            self.eq_green = list(getattr(src, "eq_green", [False] * 10))
            self.local = dict(src.local)
            self.gain_arr = list(src.gain_arr)
            self.standby_time = int(round(src.standby_time))
            self.standby_level = int(round(src.standby_level))
            for i in range(10):
                self.refresh_row(i)
            self.refresh_params()
            self.refresh_standby()
            self._draw_threshold_marker()
            self.dirty = True
            self.mark_dirty()
            try:
                self.preset_lbl.configure(text="")
            except Exception:
                pass

        def reset_default(self):
            """二次确认后，把本面板的待写入值还原为规定的默认设置。"""
            if self.dev is None:
                return
            from tkinter import messagebox
            ok = messagebox.askyesno(
                "确认还原默认值",
                "仅还原本面板（%s）对应音箱的默认设置：\n\n"
                "· 输出电平：94 dB\n"
                "· 延迟：0 ms\n"
                "· 相位校正：无（关闭）\n"
                "· 反相输入：无（关闭）\n"
                "· 全部 EQ：关闭；全部 EQ 频率 1000 Hz、Q=1、增益=0 dB\n"
                "· 待机时间：90 min；触发电平：-76 dBu\n"
                "· Logo 亮度：100（仅写入本音箱，立即生效）\n\n"
                "还原后先保留在界面中，点击“写入此音箱 / 写入全部音箱”才会写入 DSP；另一侧不受影响。\n是否继续？" % self.display_name,
                icon="warning", parent=root, default=messagebox.NO)
            if not ok:
                return
            self.model = [dict(enabled=False, frequency=1000.0, q=1.0, boost=0.0) for _ in range(10)]
            self.eq_green = [False] * 10
            self.local = {"level": 94.0, "delay": 0.0, "phase_correction": False, "phase_invert": False}
            self.standby_time = STANDBY_TIME_DEFAULT
            self.standby_level = STANDBY_LEVEL_DEFAULT
            self.dirty = True
            for i in range(10):
                self.refresh_row(i)
            self.refresh_params()
            self.refresh_standby()
            self._draw_threshold_marker()
            self.logo_val = 100
            self.apply_logo(100)
            self.set_status("● 已还原默认值（未写入 DSP）", True)
            log("✔ 已载入默认设置（仅 %s）：输出电平 94 dB、延时 0 ms、无相位校正、无反相输入、EQ 全关（频率 1000、Q 1、增益 0）、待机时间 90 min、触发电平 -76 dBu、Logo 亮度 100" % self.display_name, "ok")
            try:
                update_preview()
            except Exception:
                pass
            try:
                self.preset_lbl.configure(text="")
            except Exception:
                pass

        def export_eq_preset(self):
            """把当前界面的 10 段 PEQ 导出为 TXT 方案（不写音箱）。"""
            from tkinter import filedialog, messagebox
            try:
                self.sync_from_entries()
            except Exception:
                pass
            model_name = str(self.model_lbl.cget("text") or "preset")
            safe = "".join(ch for ch in model_name if ch.isalnum() or ch in "-_") or "preset"
            path = filedialog.asksaveasfilename(
                parent=root, title="导出 EQ 方案",
                defaultextension=".txt", initialfile="EQ_%s.txt" % safe,
                filetypes=[("EQ 方案 (*.txt)", "*.txt"), ("所有文件", "*.*")])
            if not path:
                return
            label = "%s %s" % (self.display_name, model_name)
            try:
                content = format_eq_preset(self.model, label)
                with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
                    f.write(content)
            except Exception as e:
                messagebox.showerror("导出 EQ 方案失败", str(e), parent=root)
                log("⚠ 导出 EQ 方案失败：%s" % e, "err")
                return
            fname = os.path.basename(path)
            self.preset_lbl.configure(text="已导出：%s" % fname)
            log("✔ 已导出 EQ 方案 %s（仅导出界面参数）" % fname, "ok")

        def import_eq_preset(self):
            """导入 TXT 格式 EQ 方案：只修改界面上的 10 段 PEQ，不写入音箱。"""
            from tkinter import filedialog, messagebox
            if state.get("writing"):
                log("⚠ 正在写入中，请稍候再导入 EQ 方案", "err")
                return
            path = filedialog.askopenfilename(
                parent=root, title="导入 EQ 方案",
                filetypes=[("EQ 方案 (*.txt)", "*.txt"), ("所有文件", "*.*")])
            if not path:
                return
            fname = os.path.basename(path)
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    text = f.read()
                imported = parse_eq_preset(text)
            except Exception as e:
                messagebox.showerror("导入 EQ 方案失败", "无法导入 %s：\n%s" % (fname, e), parent=root)
                log("⚠ 导入 EQ 方案失败（%s）：%s" % (fname, e), "err")
                return
            self.model = [dict(b) for b in imported]
            self.eq_green = [False] * 10
            for i in range(10):
                self.refresh_row(i)
            self.dirty = True
            self.set_status("● 已导入 EQ 方案（未写入 DSP）", True)
            self.preset_lbl.configure(text="已导入：%s" % fname)
            log("✔ 已导入 EQ 方案 %s（仅修改界面参数，未写入音箱）" % fname, "ok")
            try:
                update_preview()
            except Exception:
                pass

        def import_eq_from_rew(self):
            """从 REW 当前选中的测量读取 EQ：只更新本面板界面参数，不写入音箱。"""
            from tkinter import messagebox
            if state.get("writing"):
                log("⚠ 正在写入中，请稍候再从 REW 获取 EQ", "err")
                return
            try:
                if not rew_api_available(timeout=1.0):
                    raise RuntimeError(
                        "未连接到 REW API（127.0.0.1:4735）。\n"
                        "请先点击顶部“使用REW测量”，或在 REW 中开启 API 并打开已完成的测量。")
                mid, filters = rew_read_selected_filters(log_fn=log)
                new_model, green = rew_filters_to_model(filters)
            except Exception as e:
                messagebox.showerror("从 REW 获取 EQ 失败", str(e), parent=root)
                log("⚠ %s 从 REW 获取 EQ 失败：%s" % (self.display_name, e), "err")
                return
            self.model = [dict(b) for b in new_model]
            self.eq_green = list(green)
            for i in range(10):
                self.refresh_row(i)
            self.dirty = True
            self.set_status("● 已从 REW 导入 EQ（未写入 DSP）", True)
            try:
                self.preset_lbl.configure(text="已从 REW 导入（测量 #%d）" % mid)
            except Exception:
                pass
            enabled_count = sum(1 for x in green if x)
            log("✔ %s 已从 REW 获取 EQ（测量 #%d）：%d 段启用，其余恢复为未启用 1000Hz/Q=1/0dB；仅修改界面参数，未写入音箱" % (
                self.display_name, mid, enabled_count), "ok")
            try:
                update_preview()
            except Exception:
                pass

        def show_meter_bug_help(self):
            from tkinter import messagebox
            messagebox.showinfo(
                "电平表无响应说明",
                "这是已知的音箱固件问题（实测 KH 80 固件 1.3.8）。\n\n"
                "表现：SSC 接口（/m/audio）的输入电平读数会锁死在 −∞，之后即使重新播放声音也不会恢复刷新。\n"
                "但音箱内部的电平检测仍在工作：自动待机唤醒、声音输出、网络连接和其他参数控制都正常，"
                "只是软件无法再查询到电平读数。\n\n"
                "可能触发的情况：\n"
                "• 长时间没有输入信号，或输入电平长期处于很低的本底噪声水平；\n"
                "• 静音/有信号切换时，或软件与音箱频繁建立、断开 SSC 控制连接时；\n\n"
                "这是固件对电平查询/上报的处理异常导致的，软件无法远程复位。\n"
                "恢复方法：将音箱断电重启即可恢复电平显示。",
                parent=root)

        def _update_meter_warning(self, visible):
            if not hasattr(self, "meter_warn_row"):
                return
            if visible:
                if not getattr(self, "_meter_warn_visible", False):
                    self.meter_warn_row.pack(fill="x", pady=(2, 0), before=self.standby_row)
                    self._meter_warn_visible = True
            else:
                if getattr(self, "_meter_warn_visible", False):
                    self.meter_warn_row.pack_forget()
                    self._meter_warn_visible = False

        # ---------- 实时电平表：每只音箱由 MeterFeed 保持一条持久 TCP 连接，GUI 定时器负责绘制 ----------
        def _stop_meter(self):
            self._meter_feed = None

        def _start_meter(self, conn):
            self._meter_feed = get_meter_feed(conn)
            self._meter_db = None
            self._meter_disp = -90.0
            self._meter_peak = -90.0
            self._meter_peak_hold = 0
            self._meter_txt = None
            self._meter_temp_text = None

        def update_meter_ui(self):
            """由主线程定时调用：根据后台读数刷新数字和图形条。"""
            c = self.meter_canvas
            if self.dev is None:
                self._meter_disp = -90.0
                self._meter_peak = -90.0
                c.delete("bar")
                c.delete("pk")
                c.delete("thr")
                self.meter_val_lbl.configure(text="—", fg=MUTED)
                self.meter_volt_lbl.configure(text="")
                if getattr(self, "_meter_temp_text", None) != "音箱温度：—":
                    self._meter_temp_text = "音箱温度：—"
                    self.meter_temp_lbl.configure(text="音箱温度：—", fg=MUTED)
                self._update_meter_warning(False)
                return
            feed = getattr(self, "_meter_feed", None)
            raw = feed.value if feed is not None else None
            temp_c = getattr(feed, "temperature_c", None) if feed is not None else None
            temp_text = "音箱温度：—" if temp_c is None else "音箱温度：%.0f °C" % temp_c
            if getattr(self, "_meter_temp_text", None) != temp_text:
                self._meter_temp_text = temp_text
                self.meter_temp_lbl.configure(text=temp_text, fg=MUTED if temp_c is None else INK)
            self._update_meter_warning(raw is not None and isinstance(raw, float) and math.isinf(raw))
            if raw is None:
                target = METER_FLOOR_DB
            elif math.isinf(raw):
                target = METER_FLOOR_DB
            else:
                target = max(METER_FLOOR_DB, min(0.0, float(raw)))
            if target > self._meter_disp:
                self._meter_disp = target
            else:
                self._meter_disp = max(target, self._meter_disp - 3.0)
            disp = self._meter_disp
            if disp >= self._meter_peak:
                self._meter_peak = disp
                self._meter_peak_hold = 12
            elif self._meter_peak_hold > 0:
                self._meter_peak_hold -= 1
            else:
                self._meter_peak = max(METER_FLOOR_DB, self._meter_peak - 1.5)
            W, H = 190, 16
            c.delete("bar")
            c.delete("pk")
            frac = max(0.0, min(1.0, (disp - METER_FLOOR_DB) / METER_SPAN_DB))
            wpx = int(frac * W)
            if wpx > 0:
                color = "#d32f2f" if disp > -6.0 else ("#e0a100" if disp > -18.0 else "#1a9e4b")
                c.create_rectangle(0, 0, wpx, H, fill=color, outline="", tags="bar")
            if self._meter_peak > METER_FLOOR_DB + 0.5:
                px = int(max(0.0, min(1.0, (self._meter_peak - METER_FLOOR_DB) / METER_SPAN_DB)) * W)
                c.create_line(px, 0, px, H, fill="#16324f", width=2, tags="pk")
            self._draw_threshold_marker(c, W, H)
            if raw is None:
                self._meter_txt = None
                self.meter_val_lbl.configure(text="%6s" % "—", fg=MUTED)
                self.meter_volt_lbl.configure(
                    text="%7s %s  %6s dBu  %6s dBV" % ("—", "V ", "—", "—"), fg=MUTED)
            elif math.isinf(raw):
                self._meter_txt = None
                self.meter_val_lbl.configure(text="%6s" % "−∞", fg=MUTED)
                self.meter_volt_lbl.configure(
                    text="%7s %s  %6s dBu  %6s dBV" % ("−∞", "V ", "−∞", "−∞"), fg=MUTED)
            else:
                # 文字读数做轻微指数平滑（每 80ms 刷新一次，仅影响文字，不影响图形条）
                cur_raw = float(raw)
                if self._meter_txt is None:
                    self._meter_txt = cur_raw
                else:
                    self._meter_txt += (cur_raw - self._meter_txt) * 0.30
                shown = self._meter_txt
                self.meter_val_lbl.configure(text="%6.1f" % shown, fg=INK)
                off = getattr(self, "_meter_dbu_offset", None)
                if off is None:
                    self.meter_volt_lbl.configure(text="", fg=MUTED)
                else:
                    dbu = shown + float(off)
                    vrms = 0.7745966692 * (10.0 ** (dbu / 20.0))
                    if vrms >= 0.001:
                        vnum, vunit = "%.4f" % vrms, "V "
                    else:
                        vnum, vunit = "%.2f" % (vrms * 1000.0), "mV"
                    dbv = dbu - 2.214419
                    self.meter_volt_lbl.configure(
                        text="%7s %s  %+6.1f dBu  %+6.1f dBV" % (vnum, vunit, dbu, dbv), fg=INK)

        def reload_single(self):
            """“读取配置”按钮：只重新读取本面板对应这一只音箱的配置，不影响另一侧/另一只。"""
            if self.dev is None:
                log("⚠ %s 未连接设备，无法读取配置" % self.display_name, "err")
                return
            if state.get("writing") or state.get("scanning") or state.get("swapping"):
                log("⚠ 正在操作中，请稍候再读取配置", "err")
                return
            dev = self.dev
            try:
                self.read_btn.configure(state="disabled")
            except Exception:
                pass
            self.set_status("正在读取配置…", True, blink=True)
            log("读取配置：仅读取 %s 音箱" % self.display_name)
            side = self.side_label

            def done(fresh=None, err=None):
                try:
                    self.read_btn.configure(state="normal")
                except Exception:
                    pass
                if err is not None:
                    self.set_status("读取配置失败：%s" % str(err)[:30], False)
                    log("⚠ %s 读取配置失败：%s" % (self.display_name, err), "err")
                    return
                self.load(fresh, side)
                log("✔ %s 配置已重新读取" % self.display_name, "ok")

            def worker():
                try:
                    ifaces = [x["ifIndex"] for x in state.get("ifaces", [])] or [
                        x["ifIndex"] for x in list_interfaces()]
                    fresh = read_device(dev, ifaces, log=log)
                    root.after(0, lambda: done(fresh=fresh))
                except Exception as exc:
                    msg = str(exc)
                    root.after(0, lambda m=msg: done(err=m))

            threading.Thread(target=worker, daemon=True).start()

        def _ui_changed(self):
            """当前界面参数是否与最近一次从设备读取的快照不同（含未提交/未写入修改）。"""
            if self.snapshot_eq is None or self.snap_params is None:
                return bool(self.dirty)
            if bool(self.dirty):
                return True
            se, sp = self.snapshot_eq, self.snap_params
            for i in range(10):
                b = self.model[i]
                if bool(b["enabled"]) != bool(se["enabled"][i]):
                    return True
                if abs(float(b["frequency"]) - float(se["frequency"][i])) > 1e-6:
                    return True
                if abs(float(b["q"]) - float(se["q"][i])) > 1e-6:
                    return True
                if abs(float(b["boost"]) - float(se["boost"][i])) > 1e-6:
                    return True
            for k in ("level", "delay"):
                if abs(float(self.local[k]) - float(sp[k])) > 1e-6:
                    return True
            for k in ("phase_correction", "phase_invert"):
                if bool(self.local[k]) != bool(sp[k]):
                    return True
            if self.standby_enabled:
                if int(round(self.standby_time)) != int(round(self.standby_time_saved)):
                    return True
                if int(round(self.standby_level)) != int(round(self.standby_level_saved)):
                    return True
            sg = se.get("gain", [])
            for i in range(min(10, len(sg))):
                if i < len(self.gain_arr) and abs(float(self.gain_arr[i]) - float(sg[i])) > 1e-6:
                    return True
            return False

        def capture_ui_state(self):
            """捕获当前面板的完整参数（含未保存/未提交编辑），供交换左右时随对应音箱迁移。"""
            try:
                self.sync_from_entries()
            except Exception:
                pass
            return {
                "model": [dict(enabled=b["enabled"], frequency=b["frequency"],
                               q=b["q"], boost=b["boost"]) for b in self.model],
                "eq_green": list(getattr(self, "eq_green", [False] * 10)),
                "local": dict(self.local),
                "gain_arr": list(self.gain_arr),
                "standby_time": int(round(self.standby_time)),
                "standby_level": int(round(self.standby_level)),
                "changed": self._ui_changed(),
            }

        def apply_ui_state(self, st):
            """在重新读取设备配置之后，把交换过来的未保存当前参数覆盖到本面板（保留为未写入状态）。"""
            self.model = [dict(enabled=b["enabled"], frequency=b["frequency"],
                               q=b["q"], boost=b["boost"]) for b in st["model"]]
            self.eq_green = list(st.get("eq_green", [False] * 10))
            self.local = dict(st["local"])
            self.gain_arr = list(st["gain_arr"])
            self.standby_time = int(round(st.get("standby_time", self.standby_time)))
            self.standby_level = int(round(st.get("standby_level", self.standby_level)))
            for i in range(10):
                self.refresh_row(i)
            self.refresh_params()
            self.refresh_standby()
            self._draw_threshold_marker()
            self.dirty = True
            self.mark_dirty()

        def load(self, dev, side_label):
            self.reset_flash_state(stop_device=True)
            self.dev = dev
            cfg = dev["cfg"]
            self.snapshot_eq = eq_from_cfg(cfg)
            self.gain_arr = list(self.snapshot_eq.get("gain", [0.0] * 10))
            self.eq_green = [False] * 10
            self.dirty = False
            self.set_status("", True)
            try:
                self.preset_lbl.configure(text="")
            except Exception:
                pass
            name = cfg.get("/device/name") or dev["txt"].get("model", "")
            short_serial = str(cfg.get("/device/identity/serial", "")).rstrip("0")
            self.display_name = "%s (%s)" % (self.side_label, short_serial or name or "?")
            self.title.configure(text=self.side_label)
            self.model_lbl.configure(text=str(cfg.get("/device/identity/product") or ""))
            conn = dev["conn"]
            ip, port, scope = conn
            addr = ip + (("%" + str(scope)) if scope else "") + ":" + str(port)
            self.info1.configure(text="序列号 %s   固件 %s   %s   自动待机 %s" % (
                short_serial or "?",
                cfg.get("/device/identity/version", "?"), addr,
                "开" if cfg.get("/device/standby/enabled") else "关"))
            lvl = cfg.get("/audio/out/level")
            dly = cfg.get("/audio/out/delay")
            self.local = {
                "level": float(lvl) if isinstance(lvl, (int, float)) else 75.0,
                "delay": float(int(round(dly))) if isinstance(dly, (int, float)) else 0.0,
                "phase_correction": bool(cfg.get("/audio/out/phase_correction")) if cfg.get("/audio/out/phase_correction") is not None else False,
                "phase_invert": bool(cfg.get("/audio/in/phase_invert")) if cfg.get("/audio/in/phase_invert") is not None else False,
            }
            self.snap_params = dict(self.local)
            logo = cfg.get("/ui/logo/brightness")
            self.logo_val = int(logo) if isinstance(logo, (int, float)) else 0
            self.logo_saved = self.logo_val
            self.standby_enabled = bool(cfg.get("/device/standby/enabled"))
            st = cfg.get("/device/standby/auto_standby_time")
            self.standby_time = int(round(st)) if isinstance(st, (int, float)) else STANDBY_TIME_DEFAULT
            sl = cfg.get("/device/standby/level")
            self.standby_level = int(round(sl)) if isinstance(sl, (int, float)) else STANDBY_LEVEL_DEFAULT
            self.standby_time_saved = self.standby_time
            self.standby_level_saved = self.standby_level
            # 按检测到的型号读取预存的电平→电压换算修正值
            self._meter_dbu_offset = meter_profile_for(
                cfg.get("/device/identity/product") or name or "")
            self.refresh_standby()
            self.set_param_state(True)
            self.refresh_params()
            self._draw_threshold_marker()
            for i in range(10):
                self.model[i] = dict(enabled=self.snapshot_eq["enabled"][i],
                                     frequency=self.snapshot_eq["frequency"][i],
                                     q=self.snapshot_eq["q"][i],
                                     boost=self.snapshot_eq["boost"][i])
                self.refresh_row(i)
                self.set_row_state(i, True)
            try:
                update_preview()
            except Exception:
                pass
            self._start_meter(conn)

        def clear(self, msg="未发现设备"):
            self.reset_flash_state(stop_device=True)
            self._stop_meter()
            self._meter_db = None
            self._meter_dbu_offset = None
            self._meter_txt = None
            self.meter_val_lbl.configure(text="%6s" % "—", fg=MUTED)
            self.meter_volt_lbl.configure(
                text="%7s %s  %6s dBu  %6s dBV" % ("—", "V ", "—", "—"), fg=MUTED)
            try:
                self._meter_temp_text = "音箱温度：—"
                self.meter_temp_lbl.configure(text="音箱温度：—", fg=MUTED)
            except Exception:
                pass
            self.dev = None
            self.display_name = self.side_label
            self.snapshot_eq = None
            self.snap_params = None
            self.gain_arr = [0.0] * 10
            self.eq_green = [False] * 10
            self.dirty = False
            self.set_status("", True)
            try:
                self.preset_lbl.configure(text="")
            except Exception:
                pass
            self.title.configure(text=self.side_label)
            self.model_lbl.configure(text="")
            self.info1.configure(text=msg)
            self.local = {"level": 75.0, "delay": 0.0, "phase_correction": False, "phase_invert": False}
            self.logo_val = 0
            self.logo_saved = 0
            self.standby_enabled = False
            self.standby_time = STANDBY_TIME_DEFAULT
            self.standby_level = STANDBY_LEVEL_DEFAULT
            self.standby_time_saved = STANDBY_TIME_DEFAULT
            self.standby_level_saved = STANDBY_LEVEL_DEFAULT
            self.refresh_standby()
            self.refresh_params()
            self.set_param_state(False)
            try:
                self.meter_canvas.delete("thr")
            except Exception:
                pass
            for i in range(10):
                self.model[i] = dict(enabled=False, frequency=1000.0, q=1.0, boost=0.0)
                self.refresh_row(i)
                self.set_row_state(i, False)
            try:
                update_preview()
            except Exception:
                pass

    panels.append(Panel(0, "左"))
    panels.append(Panel(1, "右"))

    # ---------------- 本次将写入的数据预览（左右分栏） ----------------
    prevf = tk.Frame(root, bg=CARD, highlightbackground=LINE, highlightthickness=1)
    prevf.pack(fill="x", padx=12, pady=(2, 4))
    tk.Label(prevf, text="本次将写入的数据（仅显示有改动的参数）", bg=CARD, fg=MUTED,
             font=("Microsoft YaHei UI", 8, "bold"), anchor="w").pack(fill="x", padx=8, pady=(4, 0))
    pcols = tk.Frame(prevf, bg=CARD)
    pcols.pack(fill="x", padx=8, pady=(3, 6))
    pcols.grid_columnconfigure(0, weight=1, uniform="pv")
    pcols.grid_columnconfigure(2, weight=1, uniform="pv")

    def make_prev_text(parent, col):
        t = tk.Text(parent, height=8, bg="#fbfdff", fg="#12304f", relief="flat", bd=0,
                    font=("Consolas", 9), wrap="word")
        t.grid(row=0, column=col, sticky="nsew")
        t.configure(state="disabled")
        t.tag_configure("panel", foreground="#0a66c2", font=("Microsoft YaHei UI", 9, "bold"))
        t.tag_configure("none", foreground=MUTED, font=("Microsoft YaHei UI", 9))
        return t

    prev_left = make_prev_text(pcols, 0)
    tk.Frame(pcols, bg="#d7e0ec", width=2).grid(row=0, column=1, sticky="ns", padx=8)
    prev_right = make_prev_text(pcols, 2)

    def update_preview():
        for widget, p in ((prev_left, panels[0]), (prev_right, panels[1])):
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            if p.dev is None:
                widget.insert("end", "%s：未连接设备" % p.side_label, "none")
            else:
                widget.insert("end", "【%s】\n" % p.display_name, "panel")
                changes = p.pending_changes()
                if changes:
                    for c in changes:
                        widget.insert("end", "  " + c + "\n")
                else:
                    widget.insert("end", "  当前无改动\n", "none")
            widget.configure(state="disabled")

    # ---------------- log ----------------
    logf = tk.Frame(root, bg=CARD, highlightbackground=LINE, highlightthickness=1)
    logf.pack(fill="both", expand=True, padx=12, pady=(2, 10))
    tk.Label(logf, text="通信日志（SSC 读写）", bg=CARD, fg=MUTED,
             font=("Microsoft YaHei UI", 8, "bold"), anchor="w").pack(fill="x", padx=8, pady=(4, 0))
    logtxt = tk.Text(logf, height=4, bg=CARD, fg="#2b3a4b", relief="flat", bd=0,
                     font=("Consolas", 9), wrap="word")
    logtxt.pack(fill="both", expand=True, padx=8, pady=(2, 6))
    logtxt.tag_configure("ok", foreground="#0a7a2f", font=("Consolas", 9, "bold"))
    logtxt.tag_configure("err", foreground="#c62828", font=("Consolas", 9, "bold"))
    logtxt.configure(state="disabled")

    log_lock = threading.Lock()
    log_buf = []

    def log(msg, kind=None):
        with log_lock:
            log_buf.append((msg, kind))

    def drain_log():
        with log_lock:
            items = log_buf[:]
            log_buf.clear()
        if items:
            ts = datetime.now().strftime("%H:%M:%S")
            logtxt.configure(state="normal")
            for m, kind in items:
                line = "[%s] %s\n" % (ts, m)
                if kind in ("ok", "err"):
                    logtxt.insert("end", line, kind)
                else:
                    logtxt.insert("end", line)
            if int(logtxt.index("end-1c").split(".")[0]) > 400:
                logtxt.delete("1.0", "120.0")
            logtxt.see("end")
            logtxt.configure(state="disabled")
        root.after(120, drain_log)

    root.after(120, drain_log)

    def refresh_meters():
        for p in panels:
            try:
                p.update_meter_ui()
            except Exception:
                pass
        root.after(80, refresh_meters)

    root.after(250, refresh_meters)

    # ---------------- backup ----------------
    backup_dir = os.path.join(app_data_dir(), "backups")

    def save_backup(dev, model, params, gain_arr):
        os.makedirs(backup_dir, exist_ok=True)
        cfg = dev["cfg"]
        serial = str(cfg.get("/device/identity/serial", "unknown")).rstrip("0") or "unknown"
        name = cfg.get("/device/name") or dev["instance"]
        safe = "".join(ch for ch in str(name) if ch.isalnum() or ch in "-_") or "dev"
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        obj = {
            "time": ts,
            "instance": dev["instance"],
            "name": cfg.get("/device/name"),
            "serial": cfg.get("/device/identity/serial"),
            "firmware": cfg.get("/device/identity/version"),
            "level": params["level"],
            "delay": params["delay"],
            "phase_correction": params["phase_correction"],
            "phase_invert": params["phase_invert"],
            "equalizer": {
                "enabled": [bool(b["enabled"]) for b in model],
                "frequency": [float(b["frequency"]) for b in model],
                "q": [float(b["q"]) for b in model],
                "boost": [float(b["boost"]) for b in model],
                "gain": [float(x) for x in gain_arr],
            },
            "raw_snapshot": {k: cfg.get(k) for k in SNAPSHOT_PATHS},
        }
        path = os.path.join(backup_dir, "%s_%s_%s.json" % (safe, serial, ts))
        last = os.path.join(backup_dir, "_last_%s_%s.json" % (safe, serial))
        for p in (path, last):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
        return path

    # ---------------- scan logic ----------------
    side_cfg_dir = app_data_dir()

    def _apply_saved_sides(devs, left, right):
        """用 sides.json 中保存的序列号→左右位置覆盖默认分配。"""
        saved = load_side_config(side_cfg_dir)
        if not saved:
            return left, right
        by_serial = {}
        for d in devs:
            sn = str(d["cfg"].get("/device/identity/serial", "") or "").strip()
            if sn:
                by_serial[sn] = d
        sl = saved.get("left_serial") or ""
        sr = saved.get("right_serial") or ""
        saved_left = by_serial.get(sl) if sl else None
        saved_right = by_serial.get(sr) if sr else None
        if saved_left is None and saved_right is None:
            return left, right
        used = set()
        new_left, new_right = None, None
        if saved_left is not None:
            new_left = saved_left
            used.add(id(saved_left))
        if saved_right is not None and id(saved_right) not in used:
            new_right = saved_right
            used.add(id(saved_right))
        # 未在配置中的设备按默认结果/补位规则保留
        for d in (left, right):
            if d is None or id(d) in used:
                continue
            if new_left is None:
                new_left = d
                used.add(id(d))
            elif new_right is None:
                new_right = d
                used.add(id(d))
        for d in devs:
            if id(d) in used:
                continue
            if new_left is None:
                new_left = d
                used.add(id(d))
            elif new_right is None:
                new_right = d
                used.add(id(d))
        return new_left, new_right

    def classify_devices(devs):
        """把设备分配到左/右面板：优先 sides.json 的序列号→位置映射，其次 /device/name 或 mDNS 实例前缀的 Left/Right。"""
        left = right = None
        rest = []
        for d in devs:
            nm = (d["cfg"].get("/device/name") or "").lower()
            inst = d["instance"].lower()
            side = None
            for cand in (nm, inst):
                if cand.startswith("left") or "left" in cand.split("-")[0:1]:
                    side = "left"
                elif cand.startswith("right") or "right" in cand.split("-")[0:1]:
                    side = "right"
            if side == "left" and left is None:
                left = d
            elif side == "right" and right is None:
                right = d
            else:
                rest.append(d)
        for d in rest:
            if left is None:
                left = d
            elif right is None:
                right = d
        left, right = _apply_saved_sides(devs, left, right)
        # 首次发现两只音箱且尚无配置文件时，写入默认的序列号→位置映射
        if left is not None and right is not None and not os.path.exists(
                os.path.join(side_cfg_dir, SIDE_CONFIG_FILENAME)):
            try:
                save_side_config(
                    side_cfg_dir,
                    left["cfg"].get("/device/identity/serial", ""),
                    right["cfg"].get("/device/identity/serial", ""))
            except Exception:
                pass
        return left, right

    def swap_left_right():
        """交换左右：交换映射配置 → 重新读取两只音箱全部配置 → 交换含未保存内容的当前参数（仅界面迁移，不写入音箱）。"""
        if state.get("scanning") or state.get("swapping"):
            return
        if state.get("writing"):
            log("⚠ 正在写入中，请稍候再交换左右", "err")
            return
        left_dev = panels[0].dev
        right_dev = panels[1].dev
        if left_dev is None or right_dev is None:
            log("⚠ 交换左右失败：需要同时检测到左右两只音箱", "err")
            status_top.configure(text="交换左右失败：未同时发现两只音箱", fg="#ffd28a")
            return
        left_sn = str(left_dev["cfg"].get("/device/identity/serial", "") or "")
        right_sn = str(right_dev["cfg"].get("/device/identity/serial", "") or "")
        # 捕获交换前两侧的完整当前参数（含尚未写入/未提交的修改）
        old_left = panels[0].capture_ui_state()
        old_right = panels[1].capture_ui_state()
        state["swapping"] = True
        status_top.configure(text="正在交换左右：重新读取两只音箱配置…", fg="#ffd28a")
        log("交换左右：重新读取两只音箱的全部配置…")

        def finish_swap(fresh_left, fresh_right, errs):
            state["swapping"] = False
            for msg in errs:
                log("⚠ 交换左右读取失败：%s" % msg, "err")
            if fresh_left is None or fresh_right is None:
                status_top.configure(text="交换左右失败：重新读取配置失败", fg="#ffb4a8")
                log("⚠ 交换左右中止：未能重新读取两只音箱的配置，音箱位置未改变", "err")
                return
            try:
                path = save_side_config(side_cfg_dir, right_sn, left_sn)
            except Exception as e:
                status_top.configure(text="交换左右失败：写入配置文件失败", fg="#ffb4a8")
                log("⚠ 保存左右位置配置失败：%s" % e, "err")
                return
            # 先按最新读取结果装载到交换后的位置：左 = 原右设备，右 = 原左设备
            panels[0].load(fresh_right, "左 / Left")
            panels[1].load(fresh_left, "右 / Right")
            # 原面板里未保存的当前参数随对应音箱交换到另一侧面板（仅界面迁移，不写入音箱）
            if old_right.get("changed"):
                panels[0].apply_ui_state(old_right)
                log("交换左右：原右侧未保存的当前参数已交换到左侧（%s，未写入 DSP）" % panels[0].display_name)
            if old_left.get("changed"):
                panels[1].apply_ui_state(old_left)
                log("交换左右：原左侧未保存的当前参数已交换到右侧（%s，未写入 DSP）" % panels[1].display_name)
            log("✔ 已交换左右并重新读取配置：左 = %s，右 = %s；已保存到 %s（仅界面参数迁移，未向音箱写入数据）" % (
                right_sn.rstrip("0") or "?", left_sn.rstrip("0") or "?", path), "ok")
            status_top.configure(text="已交换左右（左 %s / 右 %s，未写入音箱）" % (
                right_sn.rstrip("0") or "?", left_sn.rstrip("0") or "?"), fg="#7ee2a8")

        def worker():
            ifaces = [x["ifIndex"] for x in state.get("ifaces", [])] or [
                x["ifIndex"] for x in list_interfaces()]
            errs = []
            fresh_left = fresh_right = None
            try:
                fresh_left = read_device(left_dev, ifaces, log=log)
            except Exception as e:
                errs.append("%s：%s" % (left_dev["instance"], e))
            try:
                fresh_right = read_device(right_dev, ifaces, log=log)
            except Exception as e:
                errs.append("%s：%s" % (right_dev["instance"], e))
            root.after(0, lambda: finish_swap(fresh_left, fresh_right, errs))

        threading.Thread(target=worker, daemon=True).start()

    def update_iface_combo(ifaces, keep_idx=None):
        state["ifaces"] = ifaces
        items = ["自动（全部可用网口）"]
        idx_map = {0: None}
        for it in ifaces:
            ip = (it["ipv4"][0] if it["ipv4"] else (it["ipv6"][0] if it["ipv6"] else ""))
            items.append("#%d %s (%s)" % (it["ifIndex"], it["name"], ip or it["desc"][:28]))
            idx_map[len(items) - 1] = it["ifIndex"]
        iface_box.configure(values=items)
        if keep_idx in idx_map.values() and keep_idx is not None:
            for k, v in idx_map.items():
                if v == keep_idx:
                    iface_box.current(k)
                    break
        elif iface_var.get() not in items:
            iface_box.current(0)

    def selected_ifindex():
        cur = iface_box.current()
        if cur <= 0 or not state["ifaces"]:
            return None
        return state["ifaces"][cur - 1]["ifIndex"]

    def do_scan():
        if state["scanning"] or state.get("swapping"):
            return
        state["scanning"] = True
        scan_btn.configure(state="disabled", text="扫描中…")
        status_top.configure(text="正在扫描并读取…")
        want_idx = selected_ifindex()
        logtxt.configure(state="normal")
        logtxt.delete("1.0", "end")
        logtxt.configure(state="disabled")
        with log_lock:
            log_buf.clear()

        def worker():
            ifaces = list_interfaces()
            if want_idx is not None:
                use = [want_idx]
            else:
                use = [x["ifIndex"] for x in ifaces]
            if not use:
                root.after(0, lambda: finish(ifaces, [], ["没有可用的 Up 网口"], want_idx, [], 0.0))
                return
            t0 = time.time()
            prev_count = len(state.get("devices") or [])
            try:
                devs, errs = scan_and_read(use, log=log, timeout=5.0)
                if (not devs or len(devs) < prev_count) and time.time() - t0 < 8.0:
                    log("扫描到 %d 台设备，等待 1 秒后重试一次…" % len(devs))
                    time.sleep(1.0)
                    devs2, errs2 = scan_and_read(use, log=log, timeout=4.0)
                    errs.extend(errs2)
                    if len(devs2) >= len(devs):
                        devs = devs2
            except Exception as e:
                devs, errs = [], ["扫描异常: %s" % e]
            elapsed = time.time() - t0
            root.after(0, lambda: finish(ifaces, devs, errs, want_idx, use, elapsed))

        def finish(ifaces, devs, errs, keep_idx, use, elapsed):
            update_iface_combo(ifaces, keep_idx=keep_idx)
            state["devices"] = devs
            scan_btn.configure(state="normal", text="扫描音箱")
            left, right = classify_devices(devs)
            if left:
                panels[0].load(left, "左 / Left")
            if right:
                panels[1].load(right, "右 / Right")
            if not left:
                panels[0].clear("未发现设备")
            if not right:
                panels[1].clear("未发现设备")
            state["scanning"] = False
            if devs:
                status_top.configure(text="已发现 %d 台设备" % len(devs), fg="#7ee2a8")
            elif errs:
                status_top.configure(text="发现/读取异常：%s" % errs[0][:60], fg="#ffb4a8")
            else:
                status_top.configure(text="未发现 SSC 设备（确认音箱已唤醒，或换网口重试）", fg="#ffd28a")
            for e in errs:
                log("⚠ 扫描异常：" + e, "err")
            log("扫描完成，用时 %.1fs，使用网口 ifIndex=%s" % (elapsed, use), "ok")
            root.update_idletasks()

        threading.Thread(target=worker, daemon=True).start()

    def use_rew_for_measurement():
        """查找/配置并以 API 方式启动 REW；REW 未安装时提示官方下载地址。"""
        from tkinter import messagebox
        if state.get("rew_busy"):
            return
        if state.get("scanning") or state.get("writing") or state.get("swapping"):
            log("⚠ 当前正在扫描/写入/交换，请稍后再使用 REW 测量", "err")
            return
        exe = find_rew_exe()
        if not exe:
            messagebox.showinfo(
                "未检测到 REW 5.40",
                "未在本机检测到 REW 5.40 版本。\n\n"
                "请下载 REW 5.40 版本：\n%s\n\n"
                "安装完成后再次点击“使用REW测量”。" % REW_API_DOWNLOAD_URL,
                parent=root)
            log("⚠ 未检测到 REW 5.40，请下载：%s" % REW_API_DOWNLOAD_URL, "err")
            return
        rew_ver = rew_file_version(exe)
        if not rew_version_supports_api(rew_ver):
            ver_text = ".".join(str(x) for x in rew_ver[:2]) if rew_ver else "未知"
            messagebox.showinfo(
                "REW 版本不支持 API",
                "检测到 REW 版本为 %s，需要 5.40 或更新版本才能使用本地 API。\n\n"
                "请下载 REW 5.40 版本：\n%s" % (ver_text, REW_API_DOWNLOAD_URL),
                parent=root)
            log("⚠ REW 版本 %s 不支持 API，请下载 5.40 版本：%s" % (
                ver_text, REW_API_DOWNLOAD_URL), "err")
            return

        def finish_launch(ok, msg):
            state["rew_busy"] = False
            try:
                rew_btn.configure(state="normal", text="使用REW测量")
            except Exception:
                pass
            if ok:
                status_top.configure(text="REW 已就绪（API）", fg="#7ee2a8")
                log("✔ REW API 已就绪：%s" % msg, "ok")
                messagebox.showinfo(
                    "REW 已就绪",
                    "REW 已以 API 模式启动，Configurable PEQ 已按 KH80 限值配置。\n\n"
                    "请在 REW 中对已完成的测量设置目标曲线并生成 EQ，"
                    "然后回到本程序点击对应音箱的“从REW获取EQ”。\n\n%s" % (msg or ""),
                    parent=root)
            else:
                status_top.configure(text="启动 REW 失败", fg="#ffb4a8")
                log("⚠ 启动 REW 失败：%s" % msg, "err")
                messagebox.showerror("启动 REW 失败", msg, parent=root)

        if rew_api_available(timeout=0.8):
            if not rew_registry_matches_config():
                messagebox.showinfo(
                    "REW 正在运行",
                    "检测到 REW 已在运行，但其 Configurable PEQ 限值尚未设为 KH80 配置。\n\n"
                    "请先保存并关闭 REW，然后再次点击“使用REW测量”，"
                    "程序会自动写入 KH80 限值并以 API 方式重新启动 REW。",
                    parent=root)
                log("⚠ REW 正在运行但限值未匹配，请关闭 REW 后重试", "err")
                return
            state["rew_busy"] = True
            rew_btn.configure(state="disabled", text="连接 REW…")
            status_top.configure(text="正在连接 REW…", fg="#ffd28a")
            log("REW：检测到 API 已就绪，正在确认 Configurable PEQ…")

            def worker_existing():
                try:
                    msg = rew_apply_configurable_peq_to_selected(log)
                    root.after(0, lambda m=msg: finish_launch(True, m))
                except Exception as e:
                    err = str(e)
                    root.after(0, lambda m=err: finish_launch(False, m))

            threading.Thread(target=worker_existing, daemon=True).start()
            return

        if rew_process_running():
            messagebox.showinfo(
                "REW 正在运行",
                "检测到 REW 正在运行，但没有开启本地 API。\n\n"
                "请先保存并关闭 REW，然后再次点击“使用REW测量”，"
                "程序会自动配置并以 API 方式启动 REW。",
                parent=root)
            log("⚠ 检测到 REW 正在运行但未开启 API，请关闭后重试", "err")
            return

        state["rew_busy"] = True
        rew_btn.configure(state="disabled", text="启动 REW…")
        status_top.configure(text="正在配置并启动 REW…", fg="#ffd28a")
        log("REW：正在写入 Configurable PEQ 的 KH80 限值配置…")

        def worker():
            try:
                old = write_rew_registry_config()
                log("REW：已写入 KH80 限值配置（原 equaliser=%s）" % (old.get("equaliser", "<无>"),))
                log_snapshot = rew_log_snapshot()
                t_launch = time.time()
                proc = subprocess.Popen([exe, "-api"], cwd=os.path.dirname(exe))
                log("REW：已以 API 模式启动 %s，等待 API 就绪…" % exe)
                deadline = time.time() + 35.0
                ready = False
                while time.time() < deadline:
                    if rew_api_available(timeout=0.8):
                        ready = True
                        break
                    if rew_api_unsupported_in_log(t_launch, log_snapshot):
                        try:
                            if proc.poll() is None:
                                proc.terminate()
                        except Exception:
                            pass
                        raise RuntimeError(
                            "当前安装的 REW 版本不支持本地 API（日志提示：API not supported in this build）。\n\n"
                            "请下载 REW 5.40 版本后重试：\n%s"
                            % REW_API_DOWNLOAD_URL)
                    if proc.poll() is not None:
                        raise RuntimeError("REW 启动后立即退出（退出码 %s），未能开启本地 API。" % proc.returncode)
                    time.sleep(0.5)
                if not ready:
                    raise RuntimeError("等待 REW API 启动超时（127.0.0.1:4735 未就绪）")
                msg = rew_apply_configurable_peq_to_selected(log)
                root.after(0, lambda m=msg: finish_launch(True, m))
            except Exception as e:
                err = str(e)
                root.after(0, lambda m=err: finish_launch(False, m))

        threading.Thread(target=worker, daemon=True).start()

    def on_rescan():
        do_scan()

    scan_btn.configure(command=do_scan)
    iface_box.bind("<<ComboboxSelected>>", lambda e: do_scan())
    def on_close():
        with state["meter_lock"]:
            feeds = list(state["meter_feeds"].values())
            state["meter_feeds"].clear()
        for f in feeds:
            try:
                f.close()
            except Exception:
                pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    # 启动后自动扫描一次
    root.after(250, do_scan)
    root.mainloop()


# ---------------------------------------------------------------- CLI

def run_check(ifindex=None):
    ifaces = list_interfaces()
    use = [ifindex] if ifindex else [x["ifIndex"] for x in ifaces]
    print("接口:", [(x["ifIndex"], x["name"]) for x in ifaces], "-> 使用", use)
    logs = []
    t0 = time.time()
    devs, errs = scan_and_read(use, log=logs.append, timeout=3.2)
    print("发现/读取 %d 台，用时 %.1fs" % (len(devs), time.time() - t0))
    for e in errs:
        print("  ERR", e)
    for d in devs:
        cfg = d["cfg"]
        ip, port, scope = d["conn"]
        print("\n== %s | name=%s | model=%s | serial=%s | fw=%s | %s%%%s:%s" % (
            d["instance"], cfg.get("/device/name"), cfg.get("/device/identity/product"),
            cfg.get("/device/identity/serial"), cfg.get("/device/identity/version"),
            ip, scope, port))
        print("   level=%s delay=%s phase_corr=%s phase_inv=%s standby=%s logo=%s" % (
            cfg.get("/audio/out/level"), cfg.get("/audio/out/delay"),
            cfg.get("/audio/out/phase_correction"), cfg.get("/audio/in/phase_invert"),
            cfg.get("/device/standby/enabled"), cfg.get("/ui/logo/brightness")))
        eq = eq_from_cfg(cfg)
        print("   #  启用  频率(Hz)     Q      增益(dB)")
        for i in range(10):
            print("  %2d  %-4s  %8.1f  %6.2f  %8.1f" % (
                i + 1, "on" if eq["enabled"][i] else "off",
                eq["frequency"][i], eq["q"][i], eq["boost"][i]))
    return 0 if devs else 1


def main():
    ap = argparse.ArgumentParser(description="Neumann Controller")
    ap.add_argument("--check", action="store_true", help="命令行自检（不启动界面）")
    ap.add_argument("--ifindex", type=int, default=None, help="指定网卡 ifIndex")
    args = ap.parse_args()
    if args.check:
        sys.exit(run_check(args.ifindex))
    run_gui()


if __name__ == "__main__":
    main()
