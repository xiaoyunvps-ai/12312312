# -*- coding: utf-8 -*-
"""
================================================================================
模型接口对接中心（后端专用 · 唯一登记处）
================================================================================
完整申请步骤 / 逐家说明，看同目录《API接口对接指南.md》；配置模板看 env.example。
本文件只做两件事：
  1. PROVIDERS 登记表：每家服务的公司、用途、真实接口地址、申请注册地址、
     需要的环境变量名、中文备注（前端 /ctl/wb/providers 只读展示，不提供编辑）。
  2. status()/catalog()：如实返回"已配置/待配置"，未配置绝不冒充已启用。

--------------------------------------------------------------------------------
快速配置（3 步）：
  1. vi /www/OpenMontage/.env   （按 env.example 的格式填 Key）
  2. pm2 restart studio
  3. curl -s http://127.0.0.1:4890/ctl/wb/services   # 看 configured 是否 true

核心 3 家：DeepSeek(文案,已配) + 豆包语音(配音/克隆) + 腾讯云数智人(口型同步)。
--------------------------------------------------------------------------------
接口清单总览（公司 / 用途 / 接口地址 / 申请注册）：
  DeepSeek ............ 文案生成 ....... https://api.deepseek.com/anthropic .... 申请 https://platform.deepseek.com
  豆包语音(火山引擎) ... 配音+声音克隆 .. https://openspeech.bytedance.com/api/v1/tts .. 申请 https://console.volcengine.com/speech
  腾讯云数智人 ........ 口型同步(主) ... https://vcl.tencentcloudapi.com ......... 申请 https://cloud.tencent.com/product/ivh
  火山 MediaKit ....... 口型同步(备) ... https://visual.volcengineapi.com ........ 申请 https://console.volcengine.com
  ElevenLabs .......... 备用配音 ....... https://api.elevenlabs.io/v1 ............ 申请 https://elevenlabs.io
  Fish Audio .......... 备用配音 ....... https://api.fish.audio/v1 ............... 申请 https://fish.audio
  可灵 Kling .......... 备用口型同步 ... https://api-singapore.klingai.com/v1 .... 申请 https://klingai.com
================================================================================
"""
import os
from pathlib import Path

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
ENV_FILE = ROOT / ".env"


def _load_env():
    """把服务器 .env 读进 os.environ（不覆盖已有环境变量），保证重启后 Key 不丢。"""
    if not ENV_FILE.exists():
        return
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


_load_env()


def env(name, default=""):
    """统一读环境变量（Key 只从后端读，绝不下发前端）。
    含 ★ 占位符的值视为未填写，防止误判成"已配置"。"""
    v = (os.environ.get(name, "") or default).strip()
    if "★" in v or v.startswith("你的") or v.lower() in ("xxx", "todo", "placeholder"):
        return ""
    return v


# =============================================================================
# 唯一登记表：每条接口 = 一家服务商的完整对接信息
#   id        : 服务标识（与 cn_services.service_status 键名一致）
#   company   : 服务商公司名
#   purpose   : 在本工作台里的用途
#   endpoint  : 真实接口地址（代码实际请求的 base）
#   signup    : 申请注册地址（去这里申请 Key）
#   env_keys  : 需要的环境变量名列表（在服务器 .env 配置）
#   need_all  : 是否全部 env_keys 都填了才算"已配置"（默认 True）
#   alt_keys  : 备选键组（任意一组满足即可，如腾讯云 SecretKey 或 AccessToken）
#   note      : 中文备注（申请注意点 / 计费 / 限制）
#   category  : 分类（文案/配音/口型同步）
#   enabled   : 是否已在本系统接线实现真实调用（False=仅预留位置）
# =============================================================================
PROVIDERS = [
    {
        "id": "ark_seedflash",
        "company": "字节 · 豆包 Seed Flash（火山方舟 Ark）",
        "purpose": "调度 Agent：文案生成 + 翻译 + 多模态理解（主通道）；Seedance 图生视频（图片做视频混合链）共用此 Key",
        "endpoint": "https://ark.cn-beijing.volces.com/api/v3",
        "signup": "https://console.volcengine.com/ark",
        "env_keys": ["ARK_API_KEY"],
        "note": "OpenAI 兼容 /chat/completions。模型 ID 由 .env 的 ARK_SEED_MODEL 指定（默认 doubao-seed-2-0-lite-260428；备选 doubao-seed-2-0-mini-260428 更便宜 / doubao-seed-2-1-turbo-260628 更强。注意：doubao-seed-flash-250828 等 1.6 系列官方已下线，勿再使用）。",
        "category": "文案",
        "enabled": True,
    },
    {
        "id": "deepseek",
        "company": "深度求索 DeepSeek",
        "purpose": "兜底批量文案（Seed Flash 不可用时自动顶上）",
        "endpoint": "https://api.deepseek.com/v1",
        "signup": "https://platform.deepseek.com",
        "env_keys": ["ANTHROPIC_AUTH_TOKEN"],
        "note": "OpenAI 兼容接口 HTTP 直连（api.deepseek.com/v1/chat/completions），国内服务器直连无需任何 CLI。模型 deepseek-chat（官方无 Flash 型号）。当前服务器已配置。",
        "category": "文案",
        "enabled": True,
    },
    {
        "id": "doubao",
        "company": "字节 · 豆包语音（火山引擎）",
        "purpose": "声音主通道：声音克隆 + 21 国多语种配音",
        "endpoint": "https://openspeech.bytedance.com/api/v3/tts/unidirectional",
        "signup": "https://console.volcengine.com/speech/service/8",
        "any_keys": [["DOUBAO_API_KEY"], ["DOUBAO_APP_ID", "DOUBAO_ACCESS_TOKEN"]],
        "note": "新版控制台：控制台→API Key管理 复制 API Key 填入即可（推荐，合成+克隆都走官方 v3 接口）。旧版控制台：填 APP ID + Access Token 两项。需开通「语音合成 2.0」与「声音复刻」。克隆样本建议 10-60 秒清晰人声，≤10MB。",
        "category": "配音",
        "enabled": True,
    },
    {
        "id": "xfyun",
        "company": "科大讯飞 · 开放平台",
        "purpose": "备用配音：多语种语音合成（豆包不可用时自动顶上）",
        "endpoint": "wss://tts-api.xfyun.cn/v2/tts",
        "signup": "https://www.xfyun.cn/services/tts",
        "env_keys": ["XFYUN_APP_ID", "XFYUN_API_KEY", "XFYUN_API_SECRET"],
        "note": "WebSocket v2 协议（服务器需 pip install websocket-client）。声音克隆需在讯飞控制台单独开通「声音复刻」后才可用，当前未接。",
        "category": "配音",
        "enabled": True,
    },
    {
        "id": "tencent",
        "company": "腾讯云 · 数智人",
        "purpose": "口型同步备用（可灵不可用时自动顶上；视频免训练）",
        "endpoint": "https://vcl.tencentcloudapi.com/v2/ivh/videomaker/broadcastservice/videomakenotrain",
        "signup": "https://cloud.tencent.com/product/ivh",
        "env_keys": ["TENCENT_APPKEY", "TENCENT_ACCESS_TOKEN"],
        "alt_keys": [["TENCENT_SECRETKEY"]],
        "note": "官方数智人 aPaas 接口：APP ID（appkey）与 Access Token 在数智人平台→资源管理中心→基本信息复制。需购买小时包/并发才能提交任务。TENCENT_SECRETKEY 是兼容预留，官方接口不需要，留空即可。视频需 H.264、公网可访问；成品链接保留 7 天。",
        "category": "口型同步",
        "enabled": True,
    },
    {
        "id": "volc_mediakit",
        "company": "火山引擎 · AI MediaKit",
        "purpose": "口型对齐备用（视频口型对齐，Bearer API Key）",
        "endpoint": "https://mediakit.cn-beijing.volces.com",
        "signup": "https://console.volcengine.com/imp/ai-mediakit/settings",
        "env_keys": ["VOLC_MEDIAKIT_API_KEY"],
        "note": "官方现行接口：Bearer API Key 鉴权。Key 在 AI MediaKit 控制台「API Key 管理页」创建（signup 链接直达）。输入视频 mp4 单人真人出镜≤30分钟，音频 mp3/aac/wav/m4a/flac；成品链接 24 小时有效，代码会自动下载。无需 AK/SK、无需 Action。",
        "category": "口型同步",
        "enabled": True,
    },
    {
        "id": "elevenlabs",
        "company": "ElevenLabs",
        "purpose": "备用多语言配音 / 声音克隆（海外）",
        "endpoint": "https://api.elevenlabs.io/v1",
        "signup": "https://elevenlabs.io",
        "env_keys": ["ELEVENLABS_API_KEY"],
        "note": "海外服务，国内网络可能不稳定；作为豆包不可用时的备用。多语言音色丰富。",
        "category": "配音",
        "enabled": True,
    },
    {
        "id": "fish",
        "company": "Fish Audio",
        "purpose": "备用配音 / 声音复用（海外）",
        "endpoint": "https://api.fish.audio/v1",
        "signup": "https://fish.audio",
        "env_keys": ["FISH_AUDIO_API_KEY"],
        "note": "通过 reference_id 复用已创建的声音模型。海外服务，作备用。",
        "category": "配音",
        "enabled": True,
    },
    {
        "id": "kling",
        "company": "快手 · 可灵 Kling",
        "purpose": "对口型主通道：真人视频口型同步（识别人脸+音频驱动）；图片做视频主力引擎（图生视频+音频驱动口型）",
        "endpoint": "https://api-singapore.klingai.com/v1",
        "signup": "https://app.klingai.com",
        "env_keys": ["KLING_API_KEY"],
        "note": "登录可灵官网 → 右上角头像 → 「API Key 管理」创建后填入。Bearer Token 鉴权；音频支持 base64；需传 sound_end_time（≥2000ms）。大陆账号可在下方 API 地址改为 https://api-beijing.klingai.com。腾讯云数智人作备用。",
        "category": "口型同步 / 图片做视频",
        "enabled": True,
    },
    {
        "id": "wan",
        "company": "阿里云 · 通义万相 Wan2.2-s2v（百炼）",
        "purpose": "图片做视频备用引擎：单图 + 音频一步生成数字人说话视频",
        "endpoint": "https://dashscope.aliyuncs.com/api/v1",
        "signup": "https://bailian.console.aliyun.com/",
        "env_keys": ["DASHSCOPE_API_KEY"],
        "note": "备用链路：可灵不可用时自动可切。登录阿里云百炼控制台 → 「API-KEY 管理」创建 Key 填入；需开通「通义万相」模型服务，计费约 ¥0.5/秒。",
        "category": "图片做视频",
        "enabled": True,
    },
]

_BY_ID = {p["id"]: p for p in PROVIDERS}


# =============================================================================
# 后台可编辑字段登记（/admin「AI 模型接口配置」面板的数据源）
#   URL 字段  ：面板预填官方默认地址，留空保存 = 恢复官方默认；填写 = 自定义覆盖
#   KEY 字段  ：后台只显示打码摘要（前4位****后4位），绝不下发明文；留空 = 保持不变
# =============================================================================
URL_FIELDS = {
    "ark_seedflash":  {"env": "ARK_BASE_URL",          "label": "API 地址", "default": "https://ark.cn-beijing.volces.com/api/v3"},
    "deepseek":       {"env": "DEEPSEEK_API_URL",      "label": "API 地址", "default": "https://api.deepseek.com/v1/chat/completions"},
    "doubao":         {"env": "DOUBAO_V3_TTS_URL",     "label": "API 地址", "default": "https://openspeech.bytedance.com/api/v3/tts/unidirectional"},
    "tencent":        {"env": "TENCENT_ENDPOINT",      "label": "API 地址", "default": "https://gw.tvs.qq.com"},
    "volc_mediakit":  {"env": "VOLC_MEDIAKIT_ENDPOINT", "label": "API 地址", "default": "https://mediakit.cn-beijing.volces.com"},
    "kling":          {"env": "KLING_API_BASE_URL",    "label": "API 地址", "default": "https://api-singapore.klingai.com"},
    "wan":            {"env": "DASHSCOPE_BASE",        "label": "API 地址", "default": "https://dashscope.aliyuncs.com/api/v1"},
    "elevenlabs":     {"env": "ELEVENLABS_API_URL",    "label": "API 地址", "default": "https://api.elevenlabs.io/v1"},
}
EXTRA_FIELDS = {
    "ark_seedflash": [{"env": "ARK_SEED_MODEL", "label": "模型 ID", "default": "doubao-seed-2-0-lite-260428"}],
}
# 代码里的模块常量与环境变量名不一致时，在这里登记别名（热生效用）
MODULE_ALIAS = {
    "KLING_API_BASE_URL": ("KLING_BASE", "https://api-singapore.klingai.com"),
    "ELEVENLABS_API_URL": ("ELEVEN_BASE", "https://api.elevenlabs.io/v1"),
}

FIELD_DEFAULTS = {}
for _pid, _f in URL_FIELDS.items():
    FIELD_DEFAULTS[_f["env"]] = _f["default"]
for _pid, _fs in EXTRA_FIELDS.items():
    for _f in _fs:
        FIELD_DEFAULTS[_f["env"]] = _f["default"]
for _e, (_a, _d) in MODULE_ALIAS.items():
    FIELD_DEFAULTS[_e] = _d


def editable_map():
    """后台允许修改的环境变量名 → 类型（url/text = 可清空恢复默认；key = 留空即不改）。"""
    m = {}
    for _f in URL_FIELDS.values():
        m[_f["env"]] = "url"
    for _fs in EXTRA_FIELDS.values():
        for _f in _fs:
            m[_f["env"]] = "text"
    for p in PROVIDERS:
        for k in p.get("env_keys", []):
            m[k] = "key"
        for group in (p.get("alt_keys") or []) + (p.get("any_keys") or []):
            for k in group:
                m[k] = "key"
    return m


def mask_key(v):
    """Key 打码摘要：前4位 + **** + 后4位；太短只给 ****。"""
    v = (v or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "****"
    return v[:4] + "****" + v[-4:]


def upsert_env_file(updates):
    """把 键=值 写进服务器 .env（保留全部注释与其他行，不动没提到的键）。
    值给空串 = 从 .env 删除该键（用于 URL 恢复官方默认）。
    返回 (written, removed)：实际写入 / 实际删除的键名列表。"""
    if not isinstance(updates, dict) or not updates:
        return [], []
    for k in updates:
        if not str(k).strip() or "=" in str(k) or " " in str(k):
            raise ValueError(f"非法的环境变量名: {k}")
    lines = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(updates)
    new_lines = []
    written, removed = [], []
    for line in lines:
        s = line.strip()
        matched = False
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in remaining:
                matched = True
                v = str(remaining.pop(k)).strip()
                if v:
                    new_lines.append(f"{k}={v}")
                    written.append(k)
                else:
                    removed.append(k)
        if not matched:
            new_lines.append(line)
    for k, v in remaining.items():
        v = str(v).strip()
        if v:
            new_lines.append(f"{k}={v}")
            written.append(k)
        else:
            removed.append(k)
    ENV_FILE.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
    return written, removed


def fields_payload():
    """后台「AI 模型接口配置」面板数据：每家服务的可编辑字段。
    KEY 绝不下发明文，只给 打码摘要 + 是否已配置。"""
    out = []
    for p in PROVIDERS:
        pid = p["id"]
        fields = []
        uf = URL_FIELDS.get(pid)
        if uf:
            cur = (os.environ.get(uf["env"], "") or "").strip()
            custom = bool(cur) and "★" not in cur
            fields.append({"env": uf["env"], "label": uf["label"], "type": "url",
                           "value": cur if custom else uf["default"],
                           "default": uf["default"], "custom": custom})
        for k in p.get("env_keys", []):
            v = env(k)
            fields.append({"env": k, "label": k, "type": "key",
                           "set": bool(v), "masked": mask_key(v)})
        for group in p.get("alt_keys") or []:
            for k in group:
                v = env(k)
                fields.append({"env": k, "label": k + "（可选）", "type": "key",
                               "set": bool(v), "masked": mask_key(v)})
        for gi, group in enumerate(p.get("any_keys") or []):
            for k in group:
                v = env(k)
                tag = "（方式一）" if gi == 0 else "（方式二）"
                fields.append({"env": k, "label": k + tag, "type": "key",
                               "set": bool(v), "masked": mask_key(v)})
        for f in EXTRA_FIELDS.get(pid, []):
            cur = (os.environ.get(f["env"], "") or "").strip()
            fields.append({"env": f["env"], "label": f["label"], "type": "text",
                           "value": cur if cur and "★" not in cur else f["default"],
                           "default": f["default"],
                           "custom": bool(cur) and cur != f["default"]})
        out.append({"id": pid,
                    "company": p["company"],
                    "purpose": p["purpose"],
                    "category": p["category"],
                    "enabled": bool(p.get("enabled")),
                    "configured": is_configured(pid),
                    "signup": p["signup"],
                    "note": p["note"],
                    "fields": fields})
    return out


def is_configured(provider_id):
    """某服务是否已配置。
    - 有 any_keys（任选凭据组）：任意一组全填即可。
    - 否则：主 env_keys 全填 + 备选键组 alt_keys 至少一组满足。"""
    p = _BY_ID.get(provider_id)
    if not p or not p.get("enabled"):
        return False
    any_groups = p.get("any_keys") or []
    if any_groups:
        return any(all(env(k) for k in group) for group in any_groups)
    if not all(env(k) for k in p.get("env_keys", [])):
        return False
    alt = p.get("alt_keys") or []
    if alt and not any(all(env(k) for k in group) for group in alt):
        return False
    return True


def status():
    """返回 {id: bool}，供 cn_services.service_status 复用。"""
    return {p["id"]: is_configured(p["id"]) for p in PROVIDERS if p.get("enabled")}


def catalog():
    """返回给前端「系统设置」只读展示的完整清单（绝不含任何 Key 明文）。"""
    out = []
    for p in PROVIDERS:
        out.append({
            "id": p["id"],
            "company": p["company"],
            "purpose": p["purpose"],
            "endpoint": p["endpoint"],
            "signup": p["signup"],
            "env_keys": p.get("env_keys", []),
            "any_keys": p.get("any_keys", []),
            "alt_keys": p.get("alt_keys", []),
            "note": p["note"],
            "category": p["category"],
            "enabled": bool(p.get("enabled")),
            "configured": is_configured(p["id"]),
        })
    return out


if __name__ == "__main__":
    import json
    print(json.dumps(catalog(), ensure_ascii=False, indent=2))
