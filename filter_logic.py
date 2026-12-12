import re
import logging
import csv
from pathlib import Path

# 配置日志
logger = logging.getLogger(__name__)

# 加载 Special.csv 中的屏蔽文本
BLOCKED_TEXTS = set()
PROJECT_ROOT = Path(__file__).resolve().parent
# 指向 Output_CN/Special.csv
BLOCKLIST_FILE = PROJECT_ROOT / "Output_CN" / "Special.csv"

def load_blocklist():
    """加载屏蔽词列表 (单例模式)"""
    if BLOCKED_TEXTS:
        return

    if not BLOCKLIST_FILE.exists():
        # logger.warning(f"屏蔽列表文件不存在: {BLOCKLIST_FILE}")
        return

    try:
        with open(BLOCKLIST_FILE, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # 同时加载 Dialogue 1 (原始中文) 和 Dialogue 2 (可能已被修改或注音的文本)
                # 以确保覆盖全面
                text1 = row.get('Dialogue 1 - English', '').strip()
                if text1:
                    BLOCKED_TEXTS.add(text1)
                    
                # 有时候 Special.csv 里的文本可能和 Input CSV 里的有细微差别
                # 这里我们假设只要出现在 Special.csv 里的任何文本列，都视为语气词
                # 注意：Generate_Special.csv 过程生成的 Special.csv 应该包含这些语气词
                
        # logger.info(f"已加载 {len(BLOCKED_TEXTS)} 条屏蔽文本")
    except Exception as e:
        logger.error(f"加载屏蔽列表失败: {e}")

# 模块导入时尝试加载 (或者也可以懒加载)
load_blocklist()

# 中文语气词字符（单字）—这些字符即便是 CJK 码点也算"无内容"。
# 用于把 '呃……啊……' / '哦，啊……呃……。' 这类纯语气词识别为纯动作。
_TONE_CHARS = frozenset(
    "啊嗯呃哦哎哈嘿哼唉呀哟喂喔哇噢唔吱嗨嘤嘛咳呼呵叹咯嗷嗬呜噫"
    "嗐嘎咦嘞噗咚叮哐嘶噜咕嘟啧"
)
# 多字语气/动作词（可能未被括号包裹）
_TONE_PATTERNS = (
    "咳嗽", "喘气", "叹气", "笑声", "哭声", "叹息", "轻笑", "冷笑", "大笑",
    "呻吟", "咆哮", "尖叫", "抽泣", "清嗓", "打嗝", "哈欠",
    "嘿嘿", "哈哈", "呵呵", "嘻嘻", "嘎嘎", "哼哼",
)

_STAGE_BRACKET_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|【([^【】]*)】|\*([^*]+)\*")
_ENGINE_TAG_RE = re.compile(r"<(?:Alias|Global|Font|Mag|Dur|Quest|Base)[^>]*>|<[A-Za-z0-9_=\s.-]+>")
_LEADING_INTERJECTION_RE = re.compile(
    r"^\s*(?P<prefix>"
    r"(?:呵呵+|哈哈+|嘿嘿+|嘻嘻+|咯咯+|噗嗤|噗哈哈|"
    r"唉+|哎+|哼+|咳咳+|呃+)"
    r"(?:[，,。！!？?…\.\s]+)"
    r")(?P<rest>.+)$"
)
_ENGLISH_TOKEN_RE = re.compile(r"[A-Za-z]{3,}")
_MALFORMED_ELLIPSIS_RE = re.compile(r"。{2,}|\.{2,}")
_CJK_APOSTROPHE_RE = re.compile(r"(?<=[\u4e00-\u9fff])['’`]+(?=[\u4e00-\u9fff])")
_CJK_PUNCT_SPACE_RE = re.compile(r"(?<=[，。！？、：；……])\s+(?=[\u4e00-\u9fff])")
_CJK_INNER_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])")


def normalize_tts_text(text: str) -> str:
    """Normalize punctuation and remove non-spoken game markup for natural Chinese TTS."""
    if not text:
        return ""
    out = _ENGINE_TAG_RE.sub("", text)
    out = _MALFORMED_ELLIPSIS_RE.sub("……", out)
    out = re.sub(r"…{3,}", "……", out)
    # Remove stray ASCII/curly apostrophes embedded inside transliterated lore words (e.g. 吐'目 -> 吐目)
    out = _CJK_APOSTROPHE_RE.sub("", out)
    # Tighten stray spaces after Chinese punctuation or left by mid-sentence stage tags (*咳嗽*)
    out = _CJK_PUNCT_SPACE_RE.sub("", out)
    out = _CJK_INNER_SPACE_RE.sub("", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def detect_leading_interjection(text: str) -> tuple[str, str] | None:
    """Detect unbracketed leading non-verbal interjections (e.g. '呵呵呵，...', '唉。...')
    so the Dubbing Director can audit whether to strip + splice the actor's real laugh/sigh.
    """
    if not text:
        return None
    m = _LEADING_INTERJECTION_RE.match(text.strip())
    if not m:
        return None
    prefix = m.group("prefix").strip()
    rest = m.group("rest").strip()
    if not rest:
        return None
    return prefix, rest


def detect_text_anomalies(raw_text: str, cleaned_text: str) -> list[str]:
    """Flag non-spoken markup, leading interjections, or suspicious text artifacts for review."""
    flags: list[str] = []
    if _ENGINE_TAG_RE.search(raw_text or ""):
        flags.append("engine_markup_tag")
    if _ENGLISH_TOKEN_RE.search(cleaned_text or ""):
        flags.append("untranslated_latin")
    if _MALFORMED_ELLIPSIS_RE.search(raw_text or ""):
        flags.append("malformed_ellipsis")
    lead = detect_leading_interjection(cleaned_text)
    if lead:
        flags.append(f"leading_interjection:{lead[0]}")
    return flags


_LEADING_CHOKE_TRAP_RE = re.compile(r"^\s*(?:呜+|嘶+|哈啊+|唔+|呃啊+)(?:[…—\.\s，,！!]+)")
_TRIPLE_CHAR_RE = re.compile(r"([\u4e00-\u9fff])\1\1")
_MID_WORD_STUTTER_RE = re.compile(r"([\u4e00-\u9fff])(?:、|……)\1|[\u4e00-\u9fff]……[\u4e00-\u9fff]！")
_LITERAL_ONOMATOPOEIA_RE = re.compile(r"(?:阿嚏|啦啦啦|咻[。！]|噗通|轰隆隆)")
_FLAT_EXCLAMATION_PERIOD_RE = re.compile(r"^\s*(?:哇|哦|噢|嘿|哎呀|真棒|太好了)[。，,]\s*[^！？!?\n]{1,12}。\s*$")


def diagnose_tts_script_line(raw_text: str, cleaned_text: str, stem: str = "") -> list[dict]:
    """Diagnose empirically verified TTS-hostile Chinese scripting pitfalls from past
    projects (Auri banter, 375-line PCHT pack, Quest Expansions) with actionable advice.
    """
    issues: list[dict] = []
    txt = (cleaned_text or "").strip()
    if not txt:
        return issues

    lead = detect_leading_interjection(txt)
    if lead:
        issues.append({
            "code": "leading_interjection_splice",
            "label": f"句首拟声词「{lead[0]}」",
            "advice": "建议试听原声：若原声开头有真实轻笑/叹息，可剥离拟声词并设置前导原声拼接 (--splice-sec)。",
        })

    if _LEADING_CHOKE_TRAP_RE.search(txt):
        issues.append({
            "code": "leading_choke_trap",
            "label": "句首「呜……/嘶……/哈啊」易触发哽咽怪音",
            "advice": "本地 TTS 遇到句首长拖音气声词易产生怪异哽咽，建议改写为自然口语起手（如「不行……」「哎哟，」）。",
        })

    m_tri = _TRIPLE_CHAR_RE.search(txt)
    if m_tri:
        ch = m_tri.group(1)
        issues.append({
            "code": "triple_repeat_sandhi",
            "label": f"三连字「{ch * 3}」易触发连读变调误读",
            "advice": f"三连叠字（如「冷冷冷」）易导致首字声母异化，建议改写为「好{ch}好{ch}」或加逗号断句。",
        })

    if _MID_WORD_STUTTER_RE.search(txt):
        issues.append({
            "code": "mid_word_stutter",
            "label": "词中省略号/结巴顿号易打断韵律",
            "advice": "词内省略号或结巴（如「走……开！」「跑、跑不动」）易诱发喷麦嘶声，建议写完整词并用语气指令表达虚弱/气喘。",
        })

    m_ono = _LITERAL_ONOMATOPOEIA_RE.search(txt)
    if m_ono:
        issues.append({
            "code": "literal_onomatopoeia",
            "label": f"字面拟声/哼唱词「{m_ono.group(0)}」",
            "advice": "语音模型会按字面干读「阿嚏/啦啦啦」，建议改写为自然口语台词或交由原声保留。",
        })

    if _FLAT_EXCLAMATION_PERIOD_RE.search(txt):
        issues.append({
            "code": "flat_exclamation_period",
            "label": "感叹短句以生硬句号结尾（易丢失俏皮感）",
            "advice": "直译句号（如「哇。你真高。」）易读成平淡播音腔，活泼角色建议润色为口语语气词（「呀/嘛/啦！」）。",
        })

    cjk_only = [c for c in txt if "\u4e00" <= c <= "\u9fff"]
    if len(cjk_only) == 1 and ("！" in txt or "!" in txt):
        issues.append({
            "code": "single_char_shout",
            "label": f"单字短喝「{txt}」",
            "advice": "单字爆发词建议搭配高能参考音或扩展为双音节（如「看招！」「喝呀！」）以获得更饱满的打击感。",
        })

    return issues


def extract_stage_directions(text: str) -> tuple[str, list[str], bool]:
    """剥离括号与星号舞台动作指示、游戏引擎标签，规范化标点，同时保留动作词列表供导戏参考。

    返回: (清洗后的朗读正文, 提取出的动作指示列表, 是否整句为纯动作/纯语气词)
    """
    if not text:
        return "", [], True

    normalized = text.replace("（", "(").replace("）", ")")
    normalized = _ENGINE_TAG_RE.sub(" ", normalized)
    stage_notes: list[str] = []

    def _collect(match: re.Match) -> str:
        note = next((g.strip() for g in match.groups() if g is not None), "")
        if note:
            stage_notes.append(note)
        return " "

    cleaned = _STAGE_BRACKET_RE.sub(_collect, normalized)
    cleaned = normalize_tts_text(cleaned)

    semantic = cleaned
    for pat in _TONE_PATTERNS:
        semantic = semantic.replace(pat, "")
    semantic = "".join(c for c in semantic if c not in _TONE_CHARS)
    # 像 "呢啊啊啊！" 这类以单字助词开头的纯嘶吼也不应作为台词合成
    semantic_only_particles = re.sub(r"^[呢喏呐吧啦]+$", "", re.sub(r"[^\w]", "", semantic))
    has_content = bool(re.search(r"[一-鿿A-Za-z0-9]", semantic_only_particles))

    return cleaned, stage_notes, not has_content


def clean_text_brackets(text):
    """
    去除文本中的括号及内容 (中英文括号/方括号) 以及星号动作描述 (*...*)
    返回: (清洗后的文本, 是否原本全是动作描述/纯语气词)
    """
    cleaned, _notes, is_pure_action = extract_stage_directions(text)
    return cleaned, is_pure_action

def should_skip_voice(file_name, raw_text, voice_type=None, dialogue_2=None):
    """
    统一的语音过滤逻辑。
    
    参数:
    file_name (str): 文件名 (例如 "abc.wav" 或 "abc")
    raw_text (str): 原始对话文本
    voice_type (str, optional): 声音类型
    dialogue_2 (str, optional): 备用对话列
    
    返回: 
    (should_skip: bool, reason: str, cleaned_text: str)
    """
    # 确保文件名不含路径
    if "\\" in file_name or "/" in file_name:
        file_name = file_name.replace("\\", "/").split("/")[-1]
        
    cleaned_text, is_pure_action = clean_text_brackets(raw_text)
    
    # 逻辑1: 纯动作/语气词 (原有逻辑)
    if is_pure_action:
        return True, "纯动作/语气词", cleaned_text
        
    # 逻辑2: 文件名包含 "voicepower" (不区分大小写)
    if "voicepower" in file_name.lower():
        return True, "文件名包含 voicepower", cleaned_text

    # 逻辑3: 文件名包含 "songs__" (唱歌文件，两个下划线)
    if "songs__" in file_name.lower():
        return True, "文件名包含 songs__ (唱歌)", cleaned_text
        
    # 逻辑4: 文本匹配 Special.csv 中的语气词
    # 使用 raw_text 进行匹配，因为 Blocklist 是从 raw text 提取的
    # [FIX] 同时也检查 cleaned_text，因为有时候 Special.csv 里存的是清洗过的，或者反之
    if (raw_text and raw_text.strip() in BLOCKED_TEXTS) or \
       (cleaned_text and cleaned_text in BLOCKED_TEXTS):
        return True, "文本匹配 Special.csv (语气词)", cleaned_text
    
    # 逻辑5: 文本包含特定唱歌标记 (如 "*唱歌*")
    # 忽略大小写
    if "*唱歌*" in raw_text or "*sings*" in raw_text.lower():
        return True, "文本包含唱歌标记", cleaned_text
    
    return False, None, cleaned_text
