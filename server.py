#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
かわりリモコン - なくした赤外線リモコンの代わりになるWebアプリ

    python3 server.py

同じWi-Fi内のスマホ・PCのブラウザから http://<このマシンのIP>:8765/ を開きます。

赤外線の送信は、ラズパイ + 学習リモコン基板 (https://github.com/momorara/L_remocon)
と同じ構成 (pigpio、赤外線LED = GPIO22) を使います。pigpio が使えない環境では
「シミュレーション」になり、信号の波形だけを画面に表示します。

環境変数:
    PORT      待ち受けポート (既定 8765)
    HOST      待ち受けアドレス (既定 0.0.0.0)
    IR_GPIO   赤外線LEDのGPIO番号 (既定 22 = L_remocon基板)
    ANTHROPIC_API_KEY  機種名・写真からのAI判定に使用 (無くても手動選択で使えます)
"""
import base64
import csv
import io
import json
import os
import re
try:
    import ssl
except ImportError:  # ブラウザ内 (Pyodide) には無い
    ssl = None
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ir_protocols

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
CACHE = os.path.join(BASE, "cache")
IRDB = "https://cdn.jsdelivr.net/gh/probonopd/irdb@master/codes/"
SMARTIR = "https://cdn.jsdelivr.net/gh/smartHomeHub/SmartIR@master/"      # エアコン・照明
FLIPPER = "https://cdn.jsdelivr.net/gh/Lucaslhm/Flipper-IRDB@main/"       # 照明
FLIPPER_TREE = "https://api.github.com/repos/Lucaslhm/Flipper-IRDB/git/trees/main:LED_Lighting?recursive=1"
IR_GPIO = int(os.environ.get("IR_GPIO", "22"))
AI_MODEL = "claude-opus-5-5"
MAX_BODY = 8 * 1024 * 1024
BROWSER = False  # 公開デモ版 (ブラウザ内で実行) のとき True

# ===================================================================
# 赤外線送信 (pigpio)  -- L_remocon の irrp_long.py と同じ方式
# ===================================================================
try:
    import pigpio
    _pi = pigpio.pi()
    if not _pi.connected:
        _pi = None
except Exception:
    pigpio = None
    _pi = None

_send_lock = threading.Lock()


def _carrier(gpio, freq_khz, micros):
    """搬送波 (デューティ1/3) で micros μs 点灯する波形"""
    wf = []
    cycle = 1000.0 / freq_khz
    cycles = int(round(micros / cycle))
    on = int(round(cycle / 3.0))
    sofar = 0
    for c in range(cycles):
        target = int(round((c + 1) * cycle))
        sofar += on
        off = target - sofar
        sofar += off
        wf.append(pigpio.pulse(1 << gpio, 0, on))
        wf.append(pigpio.pulse(0, 1 << gpio, off))
    return wf


def ir_send(pulses, freq_khz):
    """パルス列を送信する。pigpio が無ければ何もしない (False を返す)。

    pigpio の wave_chain は約600要素までなので、「点灯+続く消灯」を1つの波形に
    まとめて要素数を半分にする (エアコンの長い信号でも収まる)。
    """
    if _pi is None:
        return False
    pulses = ir_protocols.tidy(pulses)
    with _send_lock:
        waves, chain = {}, []
        try:
            _pi.set_mode(IR_GPIO, pigpio.OUTPUT)
            _pi.wave_add_new()
            for i in range(0, len(pulses), 2):
                pair = (pulses[i], pulses[i + 1] if i + 1 < len(pulses) else 0)
                if pair not in waves:
                    wf = _carrier(IR_GPIO, freq_khz, pair[0])
                    if pair[1]:
                        wf.append(pigpio.pulse(0, 0, pair[1]))
                    _pi.wave_add_generic(wf)
                    waves[pair] = _pi.wave_create()
                chain.append(waves[pair])
            if len(chain) > 600:
                raise RuntimeError("信号が長すぎて送信できません")
            _pi.wave_chain(chain)
            deadline = time.time() + sum(pulses) / 1e6 + 2  # 赤外線LEDを出しっぱなしにしない
            while _pi.wave_tx_busy() and time.time() < deadline:
                time.sleep(0.002)
        finally:
            _pi.wave_tx_stop()
            for w in waves.values():
                try:
                    _pi.wave_delete(w)
                except Exception:
                    pass
            _pi.write(IR_GPIO, 0)
    return True


# ===================================================================
# リモコンコードのデータベース (irdb)
# ===================================================================
_index_lock = threading.Lock()
_index = None  # {"paths": set, "brands": {brand: {type: [file, ...]}}}


def _ca_context():
    """OS既定の証明書が見つからないPython (macOSの公式版など) 向けの予備"""
    files = ["/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"]
    try:
        import certifi
        files.insert(0, certifi.where())
    except ImportError:
        pass
    for f in files:
        if os.path.exists(f):
            return ssl.create_default_context(cafile=f)
    return None


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "kawari-remocon"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        ctx = _ca_context() if isinstance(e.reason, ssl.SSLCertVerificationError) else None
        if ctx is None:
            raise
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            return r.read().decode("utf-8", "replace")


def _cached(name, url):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, name)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read()
    text = _fetch(url)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return text


def get_index():
    global _index
    with _index_lock:
        if _index is None:
            text = _cached("index.txt", IRDB + "index")
            paths, brands = set(), {}
            for line in text.splitlines():
                parts = line.strip().split("/")
                if len(parts) != 3 or not parts[2].endswith(".csv"):
                    continue
                paths.add(line.strip())
                brands.setdefault(parts[0], {}).setdefault(parts[1], []).append(parts[2])
            _index = {"paths": paths, "brands": brands}
        return _index


def get_codes(path):
    """irdb の1ファイル分のボタン一覧を返す"""
    if path not in get_index()["paths"]:
        raise KeyError(path)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", path)
    text = _cached(name, IRDB + urllib.parse.quote(path))
    seen, out = set(), []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            proto = (row.get("protocol") or "").strip()
            d, s, f = int(row["device"]), int(row["subdevice"]), int(row["function"])
        except (KeyError, ValueError, TypeError):
            continue
        key = (proto.lower(), d, s, f)
        label = (row.get("functionname") or "").strip()
        if key in seen and not label:
            continue
        seen.add(key)
        out.append({
            "name": label or "ボタン %d" % f,
            "protocol": proto, "device": d, "subdevice": s, "function": f,
            "supported": ir_protocols.supported(proto),
        })
    return out


# ===================================================================
# エアコン・照明 (実機のリモコンから取り込まれた信号を再生する)
#   SmartIR       https://github.com/smartHomeHub/SmartIR
#   Flipper-IRDB  https://github.com/Lucaslhm/Flipper-IRDB
# ===================================================================
_lock2 = threading.Lock()
_ac_index = None
_light_index = None
_json_cache = {}


def broadlink_decode(b64):
    """Broadlink形式 (Base64) を (搬送波kHz, パルス列μs) にする"""
    b = base64.b64decode(b64)
    if len(b) < 6 or b[0] != 0x26:
        raise ValueError("赤外線以外のデータです")
    data = b[4:4 + (b[2] | b[3] << 8)]
    out, i = [], 0
    while i < len(data):
        v = data[i]
        i += 1
        if v == 0:
            if i + 1 >= len(data):
                break
            v = data[i] << 8 | data[i + 1]
            i += 2
        out.append(int(round(v * 8192 / 269.0)))
    if len(out) % 2 == 0:
        out.pop()  # 末尾の消灯は不要
    if len(out) < 9:
        raise ValueError("信号が短すぎます")
    return 38.0, out


def _smartir_table(doc):
    """SmartIR の一覧 (Markdownの表) を [{code, brand, models}] にする"""
    out, seen, brand = [], set(), ""
    for line in _cached("smartir_%s" % doc, SMARTIR + "docs/" + doc).splitlines():
        if line.startswith("#### "):
            brand = line[5:].strip()
            continue
        m = re.match(r"\|\s*\[(\d+)\]\([^)]*\)\s*\|(.*)\|\s*([^|]*)\|\s*$", line)
        if not m or not m.group(3).strip().lower().startswith("broadlink") or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        models = [x.strip() for x in re.split(r"<br\s*/?>", m.group(2)) if x.strip()]
        out.append({"code": m.group(1), "brand": brand, "models": models})
    return out


def _smartir_json(kind, code):
    key = "%s/%s" % (kind, code)
    if key not in _json_cache:
        _json_cache[key] = json.loads(_cached("smartir_%s_%s.json" % (kind, code),
                                              SMARTIR + "codes/%s/%s.json" % (kind, code)))
    return _json_cache[key]


def get_ac_index():
    global _ac_index
    with _lock2:
        if _ac_index is None:
            _ac_index = _smartir_table("CLIMATE.md")
        return _ac_index


def get_ac(code):
    entry = next((e for e in get_ac_index() if e["code"] == str(code)), None)
    if entry is None:
        raise KeyError(code)
    return entry, _smartir_json("climate", entry["code"])


def ac_meta(code):
    entry, d = get_ac(code)
    return {"code": entry["code"], "brand": entry["brand"], "models": entry["models"],
            "min": d.get("minTemperature", 18), "max": d.get("maxTemperature", 30),
            "step": d.get("precision", 1) or 1,
            "modes": [m for m in d.get("operationModes", []) if m in d.get("commands", {})],
            "fans": d.get("fanModes", []), "swings": d.get("swingModes", [])}


def ac_command(code, state):
    """設定 (運転/停止・モード・風量・風向・温度) に対応する信号を返す"""
    _, d = get_ac(code)
    cmds = d.get("commands", {})
    if not state.get("power"):
        node = cmds.get("off")
    else:
        node = cmds.get(str(state.get("mode")))
        picks = [str(state.get("fan")), str(state.get("swing"))]
        try:
            temp = float(state.get("temp"))
        except (TypeError, ValueError):
            temp = None
        while isinstance(node, dict):
            key = next((k for k in picks if k in node), None)
            if key is None and temp is not None:
                key = next((k for k in node if re.match(r"^-?\d+(\.\d+)?$", k) and float(k) == temp), None)
            if key is None:
                raise ValueError("この設定の信号はデータにありません")
            node = node[key]
    if not isinstance(node, str) or not node:
        raise ValueError("この設定の信号はデータにありません")
    return broadlink_decode(node)


# 日本の照明リモコン (一覧の取得に失敗したときもこれだけは使える)
FLIPPER_LIGHTS_JP = [
    "IRIS_OHYAMA/IRIS_OHYAMA_CL-RN2_CH1.ir", "IRIS_OHYAMA/IRIS_OHYAMA_CL-RN2_CH2.ir",
    "Panasonic/Panasonic_HK9494_LED.ir",
]


def get_light_index():
    global _light_index
    with _lock2:
        if _light_index is None:
            out = []
            for e in _smartir_table("LIGHT.md"):
                if e["code"] == "1040":  # 東芝 FRC-199T は信号データが空
                    continue
                out.append({"ref": "smartir:" + e["code"], "brand": e["brand"],
                            "name": " / ".join(e["models"]) or e["code"]})
            try:
                tree = json.loads(_cached("flipper_lights.json", FLIPPER_TREE))
                files = [t["path"] for t in tree.get("tree", []) if t.get("path", "").endswith(".ir")]
            except Exception:
                files = []
            for f in sorted(set(files) | set(FLIPPER_LIGHTS_JP)):
                brand = f.split("/")[0].replace("_", " ")
                if brand.upper() == "IRIS OHYAMA":
                    brand = "Iris Ohyama"
                out.append({"ref": "flipper:" + f, "brand": brand,
                            "name": os.path.basename(f)[:-3].replace("_", " ")})
            _light_index = out
        return _light_index


def _flipper_parse(text):
    """Flipper の .ir ファイルを {ボタン名: (kHz, パルス列) または None} にする"""
    out, cur = {}, {}

    def flush():
        name = cur.get("name")
        if not name:
            return
        sig = None
        try:
            if cur.get("type") == "raw":
                data = [int(x) for x in cur.get("data", "").split()]
                if len(data) % 2 == 0:
                    data.pop()
                sig = (int(cur.get("frequency", "38000")) / 1000.0, data)
            elif cur.get("type") == "parsed":
                a = [int(x, 16) for x in cur.get("address", "").split()]
                c = [int(x, 16) for x in cur.get("command", "").split()]
                proto = cur.get("protocol", "").upper()
                if proto == "NEC":
                    sig = ir_protocols.encode("NEC1", a[0], -1, c[0])
                elif proto == "NECEXT":
                    sig = ir_protocols.nec_bytes(a[0], a[1], c[0], c[1])
                elif proto == "SAMSUNG32":
                    sig = ir_protocols.encode("NECx2", a[0], a[0], c[0])
                elif proto in ("SIRC", "SIRC15", "RC5", "RC6"):
                    name2 = {"SIRC": "Sony12", "SIRC15": "Sony15"}.get(proto, proto)
                    sig = ir_protocols.encode(name2, a[0], -1, c[0])
        except (ValueError, IndexError):
            sig = None
        key, n = name, 2
        while key in out:
            key, n = "%s %d" % (name, n), n + 1
        out[key] = sig

    for line in text.splitlines():
        if line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip() == "name":
            flush()
            cur = {}
        cur[k.strip()] = v.strip()
    flush()
    return out


def get_light(ref):
    """照明リモコン1台分の {ボタン名: (kHz, パルス列) または None}"""
    if not any(e["ref"] == ref for e in get_light_index()):
        raise KeyError(ref)
    src, _, rest = ref.partition(":")
    if src == "smartir":
        out = {}
        for name, v in _smartir_json("light", rest).get("commands", {}).items():
            for n, b64 in enumerate(x for x in (v if isinstance(v, list) else [v]) if x):
                try:
                    out[name if n == 0 else "%s %d" % (name, n + 1)] = broadlink_decode(b64)
                except ValueError:
                    pass
        return out
    key = "flipper/" + rest
    if key not in _json_cache:
        name = "flipper_" + re.sub(r"[^A-Za-z0-9._-]", "_", rest)
        _json_cache[key] = _flipper_parse(_cached(name, FLIPPER + "LED_Lighting/" + urllib.parse.quote(rest)))
    return _json_cache[key]


def light_buttons(ref):
    return [{"name": name, "ref": ref, "supported": sig is not None}
            for name, sig in get_light(ref).items()]


# ===================================================================
# 機種の判定
# ===================================================================
CATEGORIES = {
    "tv": ("テレビ", ["tv", "monitor", "plasma", "television", "lcd", "display"]),
    "recorder": ("レコーダー・プレーヤー", ["blu", "dvd", "dvr", "vcr", "pvr", "hdd", "laser disc", "video rec"]),
    "audio": ("オーディオ", ["receiver", "amplifier", "amp", "cd", "tuner", "audio", "mini system",
                            "sound", "speaker", "cassette", "stereo", "md "]),
    "projector": ("プロジェクター", ["projector"]),
    "stb": ("チューナー・STB", ["cable", "sat", "dss", "set top", "stream", "media", "tuner"]),
    "light": ("照明", ["light", "lamp"]),
    "aircon": ("エアコン", ["air con", "a/c", "hvac"]),
    "fan": ("扇風機・空調", ["fan"]),
    "other": ("その他", []),
}

# 種類ごとに、最初に試す irdb の機器種別 (小文字)
PRIMARY_TYPES = {
    "tv": ["tv", "television", "monitor", "plasma"],
    "recorder": ["blu-ray", "dvd player", "dvr", "dvd recorder", "vcr"],
    "audio": ["receiver", "amplifier", "mini system", "cd player", "tuner"],
    "projector": ["projector", "video projector"],
    "stb": ["cable box", "satellite", "dss"],
}

# キーワード → メーカー名 (irdb / SmartIR / Flipper-IRDB の表記に寄せた名前)
BRAND_ALIASES = [
    (r"sony|ソニー|bravia|ブラビア|\bkj-|\bkdl-|\bbdz-", "Sony"),
    (r"panasonic|パナソニック|viera|ビエラ|diga|ディーガ|エオリア|eolia|\bth-|\bdmr-|\bcs-|national|ナショナル", "Panasonic"),
    (r"toshiba|東芝|regza|レグザ|大清快|\bras-", "Toshiba"),
    (r"sharp|シャープ|aquos|アクオス|\blc-|\b[248]t-c|\bay-", "Sharp"),
    (r"hitachi|日立|wooo|白くまくん|\bras-[a-z]{1,2}\d", "Hitachi"),
    (r"三菱重工|mitsubishi heavy|ビーバー|\bsrk", "Mitsubishi Heavy"),
    (r"霧ヶ峰|mitsubishi electric|\bmsz-", "Mitsubishi Electric"),
    (r"mitsubishi|三菱|\breal\b|\blcd-", "Mitsubishi"),
    (r"daikin|ダイキン|うるさら|\ban\d{2}|\bs\d{2}[a-z]t|\barc\d{3}", "Daikin"),
    (r"fujitsu|富士通|nocria|ノクリア|\bas-", "Fujitsu"),
    (r"iris|アイリス|\bcl\d+[a-z]", "Iris Ohyama"),
    (r"takizumi|瀧住|タキズミ", "Takizumi"),
    (r"\bnec\b|hotalux|ホタルクス", "NEC"),
    (r"pioneer|パイオニア", "Pioneer"),
    (r"jvc|victor|ビクター", "JVC"),
    (r"yamaha|ヤマハ", "Yamaha"),
    (r"denon|デノン|デンオン", "Denon"),
    (r"onkyo|オンキヨー|オンキョー", "Onkyo"),
    (r"samsung|サムスン", "Samsung"),
    (r"\blg\b|エルジー", "LG"),
    (r"bose|ボーズ", "Bose"),
    (r"epson|エプソン", "Epson"),
    (r"sanyo|サンヨー|三洋", "Sanyo"),
    (r"philips|フィリップス", "Philips"),
    (r"marantz|マランツ", "Marantz"),
    (r"apple|アップル", "Apple"),
]
CATEGORY_WORDS = [
    (r"エアコン|air ?con|クーラー|霧ヶ峰|白くまくん|エオリア|eolia|ノクリア|nocria|うるさら|大清快|ビーバー|\bmsz-|\bsrk|\barc\d{3}", "aircon"),
    (r"照明|シーリング|ライト|電灯|light|\bled\b|\bhk9\d{3}|\bre02\d\d|\bcl-rn", "light"),
    (r"テレビ|\btv\b|bravia|regza|viera|aquos|wooo|\bkj-|\bth-|\blc-", "tv"),
    (r"レコーダ|ブルーレイ|blu-?ray|\bbd\b|dvd|diga|\bbdz-|\bdmr-", "recorder"),
    (r"アンプ|スピーカ|コンポ|オーディオ|サウンドバー|receiver|amp|audio", "audio"),
    (r"プロジェクタ|projector", "projector"),
    (r"扇風機|サーキュレーター|fan", "fan"),
]


def alias_brands(text):
    """文中のキーワードからメーカー名の候補を返す (複数可)"""
    low = text.lower()
    return [name for pat, name in BRAND_ALIASES if re.search(pat, low)]


def _norm(sv):
    return re.sub(r"[^a-z0-9]", "", sv.lower())


def ac_candidates(brands, text="", limit=40):
    """メーカー名 (と型番) からエアコンの候補を並べる。型番が一致するものを先頭に。"""
    keys = [b.lower() for b in brands]
    tnorm = _norm(text)
    out = []
    for e in get_ac_index():
        eb = e["brand"].lower()
        if not any(eb == k or eb.startswith(k + " ") or k.startswith(eb + " ") for k in keys):
            continue
        hit = any(len(_norm(m)) >= 5 and _norm(m) in tnorm for m in e["models"])
        out.append((0 if hit else 1, {
            "kind": "ac", "id": "ac:" + e["code"], "code": e["code"], "brand": e["brand"],
            "type": "エアコン", "set": "、".join(e["models"][:3]) + (" ほか" if len(e["models"]) > 3 else ""),
            "match": hit}))
    return [c for _, c in sorted(out, key=lambda x: x[0])][:limit]


def light_candidates(brands, text="", limit=40):
    keys = [b.lower() for b in brands]
    tnorm = _norm(text)
    out = []
    for e in get_light_index():
        if e["brand"].lower() not in keys:
            continue
        tokens = [_norm(t) for t in re.split(r"[ /]+", e["name"])]
        hit = any(len(t) >= 4 and re.search(r"\d", t) and t in tnorm for t in tokens)
        out.append((0 if hit else 1, {"kind": "light", "id": e["ref"], "ref": e["ref"], "brand": e["brand"],
                                      "type": "照明", "set": e["name"], "match": hit}))
    return [c for _, c in sorted(out, key=lambda x: x[0])][:limit]


def _find_brand(name, brands):
    """メーカー名を irdb の表記に合わせる"""
    if not name:
        return None
    low = name.strip().lower()
    for b in brands:
        if b.lower() == low:
            return b
    return None


def heuristic_identify(text):
    brands = get_index()["brands"]
    low = text.lower()
    names = alias_brands(text)
    if not names:
        for b in sorted(brands, key=len, reverse=True):
            if len(b) >= 3 and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(b.lower()), low):
                names = [b]
                break
    category = "other"
    for pat, cat in CATEGORY_WORDS:
        if re.search(pat, low):
            category = cat
            break
    return {"maker": names[0] if names else "", "model": text.strip(), "category": category,
            "irdb_brand": "", "alt_brands": [], "confidence": "low", "note": "", "source": "keyword"}


def ai_status():
    if BROWSER:
        return False, "公開デモ版ではAI判定と写真からの検索は使えません"
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False, "anthropic パッケージが未インストールです (pip install anthropic)"
    has_env = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
    has_profile = os.path.isdir(os.path.expanduser("~/.config/anthropic"))
    if not (has_env or has_profile):
        return False, "認証が未設定です (ant auth login か ANTHROPIC_API_KEY)"
    return True, ""


IDENTIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "maker": {"type": "string", "description": "メーカー名 (日本語可)。不明なら空文字"},
        "model": {"type": "string", "description": "型番・機種名。不明なら空文字"},
        "category": {"type": "string", "enum": list(CATEGORIES.keys())},
        "irdb_brand": {"type": "string",
                       "description": "メーカー一覧の中から完全一致で1つ。該当なしは空文字"},
        "alt_brands": {"type": "array", "items": {"type": "string"},
                       "description": "同じリモコン信号を使う可能性がある一覧内の別メーカー (OEM元など)"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "note": {"type": "string", "description": "利用者向けの短い補足 (日本語、1〜2文)"},
    },
    "required": ["maker", "model", "category", "irdb_brand", "alt_brands", "confidence", "note"],
    "additionalProperties": False,
}

IDENTIFY_SYSTEM = """家庭用電化製品の赤外線リモコンをなくした人を手伝います。
利用者が入力した機種名、または製品本体・銘板・型番ラベル・リモコンの写真から、
どのメーカーのどんな種類の機器かを判定してください。

判定結果は、リモコンコードのデータベースを引くために使います。irdb_brand には
下のメーカー一覧にある名前をそのまま (大文字小文字も同じに) 入れてください。
一覧に無いメーカーの場合は空文字にし、OEM元など同じ信号を使いそうなメーカーが
一覧にあれば alt_brands に入れてください。写真や文字から読み取れないことは
推測で埋めず、confidence を low にして note に何が分かれば特定できるかを書いてください。

メーカー一覧:
%s"""


def ai_identify(text, image):
    import anthropic

    brands = get_index()["brands"]
    content = []
    if image:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": image["media_type"], "data": image["data"]}})
    content.append({"type": "text", "text":
                    "機種名の入力: %s" % text if text else "写真の機器を判定してください。"})

    client = anthropic.Anthropic()
    try:
        resp = client.beta.messages.create(
            model=AI_MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": IDENTIFY_SCHEMA}},
            system=IDENTIFY_SYSTEM % ", ".join(sorted(brands)),
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.AuthenticationError:
        raise RuntimeError("AIの認証に失敗しました。APIキーを確認してください。")
    except anthropic.RateLimitError:
        raise RuntimeError("AIが混み合っています。少し待ってからもう一度お試しください。")
    except anthropic.APIStatusError as e:
        raise RuntimeError("AIの呼び出しでエラーになりました (%s)" % e.status_code)
    except anthropic.APIConnectionError:
        raise RuntimeError("AIに接続できませんでした。ネットワークを確認してください。")

    if resp.stop_reason == "refusal":
        raise RuntimeError("AIがこの入力を判定できませんでした。")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("AIの応答が途中で切れました。もう一度お試しください。")
    data = json.loads(next(b.text for b in resp.content if b.type == "text"))
    data["irdb_brand"] = _find_brand(data.get("irdb_brand"), brands) or ""
    data["alt_brands"] = [b for b in (_find_brand(x, brands) for x in data.get("alt_brands", [])) if b]
    data["source"] = "ai"
    return data


def candidates_for(brand, category, limit=12):
    """メーカーと種類から、試すコードセットの候補を並べる"""
    if category == "aircon":
        return ac_candidates([brand], limit=max(limit, 40))
    if category == "light":
        return light_candidates([brand], limit=max(limit, 40))
    types = get_index()["brands"].get(brand, {})
    words = CATEGORIES.get(category, ("", []))[1]

    primary = PRIMARY_TYPES.get(category, [])

    def score(t):
        low = t.lower()
        if low in primary:
            return primary.index(low) / 100.0  # その種類そのもの
        if low.startswith("unknown"):
            return 2
        return 1 if any(w in low for w in words) else 3

    out = []
    for t in sorted(types, key=lambda t: (score(t), t)):
        if category != "other" and words and score(t) == 3:
            continue
        for f in sorted(types[t]):
            out.append({"kind": "irdb", "id": "%s/%s/%s" % (brand, t, f),
                        "path": "%s/%s/%s" % (brand, t, f), "brand": brand,
                        "type": t, "set": f[:-4], "match": score(t) < 2})
    return out[:limit]


def identify(text, image):
    ok, _ = ai_status()
    info, warning = None, ""
    if ok:
        try:
            info = ai_identify(text, image)
        except Exception as e:  # AIが失敗してもキーワード判定で続ける
            warning = str(e)
    if info is None:
        if not text:
            raise RuntimeError(warning or "写真からの判定にはAIの設定が必要です。機種名を入力するか、メーカーを選んでください。")
        info = heuristic_identify(text)
    # メーカー名は AI の答えと入力文の両方から拾う
    hay = " ".join([info.get("maker", ""), info.get("model", ""), text])
    names = alias_brands(hay)
    irdb = get_index()["brands"]
    for b in [info.get("irdb_brand")] + info.get("alt_brands", []):
        if b and b not in names:
            names.append(b)
    cands = []
    if info["category"] == "aircon":
        cands = ac_candidates(names, hay)
    elif info["category"] == "light":
        cands = light_candidates(names, hay)
    else:
        for b in names:
            if b in irdb:
                cands += candidates_for(b, info["category"])
    info["category_label"] = CATEGORIES[info["category"]][0]
    return {"info": info, "candidates": cands, "warning": warning}


# ===================================================================
# HTTP
# ===================================================================
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json",
        ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/manifest+json"}


def _safe_key(name):
    return re.sub(r"[^0-9A-Za-z+\-_.]", "_", name.strip()) or "key"


def api_get(path, q):
    """GET /api/* の中身。(ステータス, JSONにする値, 追加ヘッダ) を返す"""
    try:
        if path == "/api/status":
            ok, why = ai_status()
            return 200, {"ir": "pigpio" if _pi is not None else "simulate", "gpio": IR_GPIO,
                         "ai": ok, "ai_reason": why, "mode": "browser" if BROWSER else "server"}, {}
        if path == "/api/brands":
            brands = get_index()["brands"]
            uniq = lambda xs: sorted(set(xs), key=lambda x: x.lower())
            return 200, {
                "brands": sorted(brands, key=lambda x: x.lower()),
                "ac_brands": uniq(e["brand"] for e in get_ac_index()),
                "light_brands": uniq(e["brand"] for e in get_light_index()),
                "categories": {k: v[0] for k, v in CATEGORIES.items()}}, {}
        if path == "/api/candidates":
            cat = q.get("category", ["other"])[0]
            brand = q.get("brand", [""])[0]
            if cat not in ("aircon", "light"):
                brand = _find_brand(brand, get_index()["brands"])
            if not brand:
                return 404, {"error": "メーカーが見つかりません"}, {}
            return 200, {"candidates": candidates_for(brand, cat, 60)}, {}
        if path == "/api/ac":
            return 200, ac_meta(q.get("code", [""])[0]), {}
        if path == "/api/light":
            return 200, {"buttons": light_buttons(q.get("ref", [""])[0])}, {}
        if path == "/api/codes":
            return 200, {"buttons": get_codes(q.get("path", [""])[0])}, {}
        if path == "/api/export":
            path, ref = q.get("path", [""])[0], q.get("ref", [""])[0]
            records = {}
            if ref:
                for name, sig in get_light(ref).items():
                    if sig is not None:
                        records.setdefault(_safe_key(name), ir_protocols.tidy(sig[1]))
                path = ref.split(":", 1)[1].rsplit(".", 1)[0] + ".csv"
            else:
                for b in get_codes(path):
                    if b["supported"]:
                        key = _safe_key(b["name"])
                        if key not in records:
                            records[key] = ir_protocols.encode(
                                b["protocol"], b["device"], b["subdevice"], b["function"])[1]
            fname = _safe_key(path[:-4].replace("/", "_")) + ".json"
            return 200, records, {"Content-Disposition": 'attachment; filename="%s"' % fname}
        return 404, {"error": "not found"}, {}
    except KeyError:
        return 404, {"error": "リモコンのデータが見つかりません"}, {}
    except Exception as e:
        return 502, {"error": "データの取得に失敗しました: %s" % e}, {}


def api_post(path, data):
    """POST /api/* の中身。(ステータス, JSONにする値, 追加ヘッダ) を返す"""
    if path == "/api/send":
        kind = data.get("kind") or "irdb"
        try:
            if kind == "ac":
                freq, pulses = ac_command(data.get("code"), data.get("state") or {})
                fam = "エアコン (実機リモコンの取り込みデータ)"
            elif kind == "light":
                sig = get_light(str(data.get("ref"))).get(str(data.get("name")))
                if sig is None:
                    return 400, {"error": "このボタンの信号はデータにありません"}, {}
                freq, pulses = sig
                fam = "照明 (公開データ)"
            else:
                freq, pulses = ir_protocols.encode(
                    data.get("protocol"), data.get("device"), data.get("subdevice", -1), data.get("function"))
                fam = ir_protocols.family(data.get("protocol"))
        except KeyError:
            return 404, {"error": "リモコンのデータが見つかりません"}, {}
        except (ValueError, TypeError) as e:
            return 400, {"error": str(e)}, {}
        except Exception as e:
            return 502, {"error": "データの取得に失敗しました: %s" % e}, {}
        try:
            sent = ir_send(pulses, freq)
        except Exception as e:
            return 500, {"error": "赤外線の送信に失敗しました: %s" % e}, {}
        return 200, {"sent": sent, "freq_khz": freq, "pulses": pulses, "family": fam}, {}

    if path == "/api/identify":
        text = str(data.get("text") or "").strip()[:200]
        image = data.get("image")
        if image:
            if image.get("media_type") not in ("image/jpeg", "image/png", "image/webp"):
                return 400, {"error": "画像は JPEG / PNG / WebP にしてください"}, {}
            try:
                base64.b64decode(image.get("data", ""), validate=True)
            except Exception:
                return 400, {"error": "画像を読み取れませんでした"}, {}
        if not text and not image:
            return 400, {"error": "機種名を入力するか、写真を選んでください"}, {}
        try:
            return 200, identify(text, image), {}
        except Exception as e:
            return 502, {"error": str(e)}, {}

    return 404, {"error": "not found"}, {}


def browser_call(url, body):
    """公開デモ版 (ブラウザ内で動かす場合) の入口。static/worker.js から呼ばれる"""
    u = urllib.parse.urlparse(url)
    if body is None:
        status, obj, headers = api_get(u.path, urllib.parse.parse_qs(u.query))
    else:
        status, obj, headers = api_post(u.path, json.loads(body))
    return json.dumps({"status": status, "obj": obj, "headers": headers}, ensure_ascii=False)


class Handler(BaseHTTPRequestHandler):
    server_version = "KawariRemocon/1.0"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, msg, status=400):
        self._json({"error": msg}, status)

    def _static(self, rel):
        rel = rel.lstrip("/") or "index.html"
        path = os.path.normpath(os.path.join(STATIC, rel))
        if not path.startswith(STATIC + os.sep) or not os.path.isfile(path):
            return self._error("not found", 404)
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(os.path.splitext(path)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        status, obj, headers = api_get(url.path, urllib.parse.parse_qs(url.query))
        self._json(obj, status, headers)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > MAX_BODY:
                return self._error("データが大きすぎます", 413)
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, TypeError):
            return self._error("リクエストの形式が正しくありません")
        status, obj, headers = api_post(self.path, data)
        self._json(obj, status, headers)


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    mode = "pigpio (GPIO%d)" % IR_GPIO if _pi is not None else "シミュレーション (pigpio なし)"
    print("かわりリモコン  http://%s:%d/   赤外線送信: %s" % (host, port, mode), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
