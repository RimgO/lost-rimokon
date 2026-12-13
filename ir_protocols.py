# -*- coding: utf-8 -*-
"""
赤外線リモコン信号の生成

(プロトコル名, device, subdevice, function) から、送信するパルス列を作ります。
パルス列は L_remocon / irrp.py と同じ形式です:
    [点灯μs, 消灯μs, 点灯μs, ...]   (点灯で始まり点灯で終わる)

NEC / 家製協(AEHA) / SONY のタイミングは
https://elm-chan.org/docs/ir_format.html の値に従っています。
  NEC   : T=562μs  38kHz  リーダー 16T/8T   0=1T/1T 1=1T/3T
  家製協: T=425μs  38kHz  リーダー  8T/4T   0=1T/1T 1=1T/3T
  SONY  : T=600μs  40kHz  リーダー  4T/1T   0=1T/1T 1=2T/1T
プロトコル名と引数は irdb (https://github.com/probonopd/irdb) の表記です。
"""

_toggle = 0  # RC5 / RC6 のトグルビット (送信のたびに反転)


def _lsb(value, n):
    return [(value >> i) & 1 for i in range(n)]


def _msb(value, n):
    return [(value >> i) & 1 for i in reversed(range(n))]


def _distance(bits, t, one=3, zero=1):
    """パルス距離変調: 点灯 1T のあと、消灯の長さで 0/1 を表す"""
    out = []
    for b in bits:
        out += [t, t * (one if b else zero)]
    return out


def _join(frames, period_us=None, gap_us=None):
    """フレームをつなぐ。period_us なら周期一定、gap_us なら固定の間隔。"""
    out = []
    for i, f in enumerate(frames):
        out += f
        if i < len(frames) - 1:
            gap = gap_us if gap_us is not None else max(period_us - sum(f), 5000)
            out.append(gap)
    return out


def _merge(levels):
    """[(点灯か, μs), ...] を点灯始まり・点灯終わりのパルス列にまとめる"""
    runs = []
    for on, dur in levels:
        if runs and runs[-1][0] == on:
            runs[-1][1] += dur
        else:
            runs.append([on, dur])
    while runs and not runs[0][0]:
        runs.pop(0)
    while runs and not runs[-1][0]:
        runs.pop()
    return [d for _, d in runs]


# ---------------------------------------------------------------- NEC
def _nec(d, s, f, leader=(16, 8), default_s=None):
    t = 562
    if s < 0:
        s = default_s if default_s is not None else (~d & 0xFF)
    bits = _lsb(d, 8) + _lsb(s, 8) + _lsb(f, 8) + _lsb(~f & 0xFF, 8)
    return 38.0, [leader[0] * t, leader[1] * t] + _distance(bits, t) + [t]


def nec_bytes(b0, b1, b2, b3):
    """NECフレームを4バイトそのままで作る (反転ではない拡張コード用)"""
    t = 562
    bits = _lsb(b0, 8) + _lsb(b1, 8) + _lsb(b2, 8) + _lsb(b3, 8)
    return 38.0, [16 * t, 8 * t] + _distance(bits, t) + [t]


def tidy(pulses, tolerance=1.2):
    """実機から取り込んだ信号のばらつきをそろえる (点灯・消灯ごとに近い長さを平均)"""
    out = list(pulses)
    for base in (0, 1):
        vals = sorted(set(out[base::2]))
        mapping, group = {}, []
        for v in vals + [None]:
            if v is not None and (not group or v < group[0] * tolerance):
                group.append(v)
                continue
            if group:
                n = sum(out[base::2].count(g) for g in group)
                mean = int(round(sum(g * out[base::2].count(g) for g in group) / float(n)))
                for g in group:
                    mapping[g] = mean
            group = [v]
        out[base::2] = [mapping[v] for v in out[base::2]]
    return out


def _necx(d, s, f):
    # サムスン等。リーダーが 8T/8T (4.5ms/4.5ms)
    return _nec(d, s, f, leader=(8, 8), default_s=d)


# ------------------------------------------------------ 家製協 (AEHA)
def _aeha_frame(byte_list):
    t = 425
    bits = []
    for b in byte_list:
        bits += _lsb(b, 8)
    return [8 * t, 4 * t] + _distance(bits, t) + [t]


def _panasonic(d, s, f):
    # 家製協フォーマット、カスタマーコード 0x2002 (パナソニック)
    if s < 0:
        s = 0
    return 38.0, _aeha_frame([0x02, 0x20, d, s, f, d ^ s ^ f])


# --------------------------------------------------------------- SONY
def _sony(addr_bits):
    def enc(d, s, f):
        t = 600
        bits = _lsb(f, 7)
        if addr_bits == 20:
            bits += _lsb(d, 5) + _lsb(max(s, 0), 8)
        else:
            bits += _lsb(d, addr_bits - 7)
        frame = [4 * t]
        for b in bits:
            frame += [t, 2 * t if b else t]
        # 仕様上 3 回以上の連続送信が必要 (周期 45ms)
        return 40.0, _join([frame] * 3, period_us=45000)
    return enc


# ---------------------------------------------------------------- JVC
def _jvc(d, s, f):
    t = 525
    bits = _lsb(d, 8) + _lsb(f, 8)
    return 38.0, [16 * t, 8 * t] + _distance(bits, t) + [t]


# -------------------------------------------------------- Sharp / Denon
def _sharp_like(ext1, ext2):
    def enc(d, s, f):
        t = 264
        a = _lsb(d, 5) + _lsb(f, 8) + _lsb(ext1, 2)
        b = _lsb(d, 5) + _lsb(~f & 0xFF, 8) + _lsb(ext2, 2)
        f1 = _distance(a, t, one=7, zero=3) + [t]
        f2 = _distance(b, t, one=7, zero=3) + [t]
        return 38.0, _join([f1, f2], gap_us=165 * t)
    return enc


# ---------------------------------------------------------- RC5 / RC6
def _rc5(d, s, f):
    global _toggle
    _toggle ^= 1
    t = 889
    bits = [1, 0 if f & 0x40 else 1, _toggle] + _msb(d, 5) + _msb(f & 0x3F, 6)
    levels = []
    for b in bits:
        levels += [(False, t), (True, t)] if b else [(True, t), (False, t)]
    return 36.0, _merge(levels)


def _rc6(d, s, f):
    global _toggle
    _toggle ^= 1
    t = 444

    def bit(b, w=1):
        return [(True, w * t), (False, w * t)] if b else [(False, w * t), (True, w * t)]

    levels = [(True, 6 * t), (False, 2 * t)] + bit(1)
    for b in (0, 0, 0):
        levels += bit(b)
    levels += bit(_toggle, 2)
    for b in _msb(d, 8) + _msb(f, 8):
        levels += bit(b)
    return 36.0, _merge(levels)


_ENCODERS = {
    "nec": _nec, "nec1": _nec, "nec2": _nec,
    "necx": _necx, "necx1": _necx, "necx2": _necx,
    "panasonic": _panasonic,
    "sony12": _sony(12), "sony15": _sony(15), "sony20": _sony(20),
    "jvc": _jvc,
    "sharp": _sharp_like(1, 2),
    "denon": _sharp_like(0, 3),
    "rc5": _rc5,
    "rc6": _rc6,
}

# 画面に出す方式名
FAMILY = {
    "nec": "NECフォーマット", "nec1": "NECフォーマット", "nec2": "NECフォーマット",
    "necx": "NEC系 (リーダー4.5ms)", "necx1": "NEC系 (リーダー4.5ms)", "necx2": "NEC系 (リーダー4.5ms)",
    "panasonic": "家製協(AEHA)フォーマット",
    "sony12": "SONYフォーマット 12bit", "sony15": "SONYフォーマット 15bit", "sony20": "SONYフォーマット 20bit",
    "jvc": "JVC", "sharp": "シャープ", "denon": "デノン", "rc5": "RC-5", "rc6": "RC-6",
}


def supported(protocol):
    return str(protocol).strip().lower() in _ENCODERS


def family(protocol):
    return FAMILY.get(str(protocol).strip().lower(), str(protocol))


def encode(protocol, device, subdevice, function):
    """(搬送波kHz, パルス列μs) を返す。未対応のプロトコルは ValueError。"""
    key = str(protocol).strip().lower()
    if key not in _ENCODERS:
        raise ValueError("未対応のプロトコルです: %s" % protocol)
    d, s, f = int(device), int(subdevice), int(function)
    if not (0 <= d <= 255 and -1 <= s <= 255 and 0 <= f <= 255):
        raise ValueError("コードの値が範囲外です")
    freq, pulses = _ENCODERS[key](d, s, f)
    return freq, [int(round(p)) for p in pulses]
