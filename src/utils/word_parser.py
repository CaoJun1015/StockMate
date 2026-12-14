"""
Word 解析模块：读取上游价格表 docx，提取机型列表
重写版本：更稳健的按前缀分割与逐字段提取
支持WPS和微软Office格式
"""

import re
import zipfile
import xml.etree.ElementTree as ET
from docx import Document

# 已知机型前缀列表（按匹配优先级排列，越长越优先）
KNOWN_PREFIXES = [
    "小新Pro16GT-ultra", "小新Pro16GT-", "小新Pro16C-", "小新Pro16-",
    "小新Pro14C-", "小新Pro14GT-", "小新Pro14-",
    "小新SE-16C-", "小新SE-14C-", "小新SE-16", "小新SE-14",
    "小新SE-16C", "小新SE-14C",
    "Y9000P-16", "Y9000P", "Y7000P", "Y7000",
    "R9000P", "R9000", "r9000p", "r9000",
    "联想来酷", "来酷",
    "拯救者",
    "雷神E1", "雷神14英寸", "雷神",
    "ThinkPad", "ThinkBook", "Think",
]

# CPU 正则（大小写通吃）
CPU_PATTERN = re.compile(
    r'(I[3579][-\s]?\d{3,5}[A-Za-z]*|R[579][-\s]?\d{3,4}[A-Za-z]*'
    r'|U\d+[-\s]?\d*[A-Za-z]*|ultra\d+[-\s]?\d*[A-Za-z]*)',
    re.IGNORECASE
)


def parse_word_pricelist(filepath):
    """
    解析上游价格 Word 文档，返回机型字典列表。
    支持WPS和微软Office格式。
    """
    # 先尝试标准python-docx解析
    try:
        doc = Document(filepath)
        raw_segments = extract_text_from_docx(doc)
    except Exception as e:
        # 如果标准方法失败，尝试直接解析XML
        print(f"标准解析失败，尝试兼容模式: {e}")
        try:
            raw_segments = extract_text_from_xml(filepath)
        except Exception as e2:
            print(f"兼容模式也失败: {e2}")
            return []
    
    # 合并碎片：如果一个片段极短（<8字符）且看起来是上一段的尾部，则合并
    merged = []
    for seg in raw_segments:
        if merged and _is_tail_fragment(seg):
            merged[-1] += " " + seg
        else:
            merged.append(seg)

    # 对每个 merged 段，再按机型前缀分割（一段可能包含多条）
    records = []
    for seg in merged:
        sub = _split_by_prefix(seg)
        records.extend(sub)

    # 逐条解析
    products = []
    for rec in records:
        if len(rec) < 6:  # 太短不可能是一条完整记录
            continue
        parsed = _parse_single_record(rec)
        if parsed and parsed.get("series") and parsed["series"] != "未识别":
            products.append(parsed)

    return products


def _segments(text):
    """以至少三个连续空格或制表符分隔，忽略空片段。"""
    for part in re.split(r'[ \t]{3,}', text.strip()):
        part = part.strip()
        if part:
            yield part


def extract_text_from_docx(doc):
    """优先使用段落，只有段落为空时才读取表格。"""
    segments = [part for paragraph in doc.paragraphs for part in _segments(paragraph.text)]
    if not segments and doc.tables:
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    segments.extend(_segments(cell.text))
    return segments


def extract_text_from_xml(filepath):
    """直接从 docx 的 XML 结构提取文本（兼容 WPS）。"""
    with zipfile.ZipFile(filepath, 'r') as zf:
        if 'word/document.xml' not in zf.namelist():
            raise Exception("无法找到document.xml")
        root = ET.fromstring(zf.read('word/document.xml'))

    namespaces = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}

    def text_parts(node):
        text = ''.join(t.text or '' for t in node.findall('.//w:t', namespaces))
        return _segments(text)

    segments = [part for para in root.findall('.//w:p', namespaces) for part in text_parts(para)]
    if not segments:
        for table in root.findall('.//w:tbl', namespaces):
            for row in table.findall('.//w:tr', namespaces):
                for cell in row.findall('.//w:tc', namespaces):
                    segments.extend(text_parts(cell))
    return segments


def _is_tail_fragment(text):
    """判断是否像是上一条的尾部碎片"""
    text = text.strip()
    if not text:
        return True
    # 纯数字+单位+颜色词，不是独立机型
    if re.match(r'^\d+[GgTt]', text):
        return True
    if re.match(r'^\d+\s*50\d{0,2}', text):  # 5060, 5070
        return True
    if re.match(r'^(新品|黑色|白色|碳晶灰|鸽子灰|银灰|WIN\d+)', text):
        return True
    return len(text) < 10 and not text.startswith(tuple(KNOWN_PREFIXES))


def _split_by_prefix(text):
    """同一位置可能命中长短多个前缀，只需要一个切分点。"""
    positions = set()
    for prefix in KNOWN_PREFIXES:
        pos = text.find(prefix)
        while pos != -1:
            if pos == 0 or not (text[pos-1].isalnum() or text[pos-1] == '）'):
                positions.add(pos)
            pos = text.find(prefix, pos + 1)

    if not positions:
        return [text]

    starts = sorted(positions)
    ends = starts[1:] + [len(text)]
    return [text[start:end].strip() for start, end in zip(starts, ends)]


def _expand_sizes(text):
    """先处理成对的容量，再处理单个容量，保留原来的匹配次序。"""
    text = re.sub(r'/(\d+)/(\d+)T', r' \1 \2T', text)
    text = re.sub(r'/(\d+)/(\d+)G', r' \1 \2G', text)
    text = re.sub(r'/(\d+)T', r' \1T', text)
    return re.sub(r'/(\d+)G', r' \1G', text)


def _parse_single_record(text):
    """解析单条记录，提取各字段。"""
    raw = text.strip()
    if not raw:
        return None

    result = {"raw": raw}

    # ---- 1. 提取系列名 ----
    series = None
    for prefix in KNOWN_PREFIXES:
        if raw.startswith(prefix):
            series = prefix
            break

    if series:
        result["series"] = series
        remainder = raw[len(series):].strip()
    else:
        # 尝试通用匹配：第一串连续字母数字+短横
        m = re.match(r'^([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9\-]*)', raw)
        if m and len(m.group(1)) >= 2:
            result["series"] = m.group(1)
            remainder = raw[len(m.group(1)):].strip()
        else:
            result["series"] = "未识别"
            remainder = raw

    # ---- 2. 清理 series 中的"联想来酷"前缀 ----
    result["series"] = result["series"].replace("联想来酷", "").strip()
    if not result["series"] or result["series"] == "未识别":
        # 如果去掉联想来酷后空了，尝试从 remainder 再取
        m = re.match(r'^([\u4e00-\u9fa5A-Za-z0-9\-]+)', remainder)
        if m:
            result["series"] = m.group(1)
            remainder = remainder[len(m.group(1)):].strip()

    if not result.get("series"):
        result["series"] = "未识别"
        return None

    remainder = _expand_sizes(remainder)

    # ---- 3. 提取 CPU ----
    cpu_m = CPU_PATTERN.search(remainder)
    if cpu_m:
        result["cpu"] = cpu_m.group(0).strip().upper()
        remainder = remainder[:cpu_m.start()] + remainder[cpu_m.end():]
    else:
        # 可能 CPU 被包含在 series 名里（如 ultra5-225）
        cpu_in_s = CPU_PATTERN.search(result["series"])
        if cpu_in_s:
            result["cpu"] = cpu_in_s.group(0).strip().upper()
            result["series"] = result["series"].replace(cpu_in_s.group(0), "").strip().rstrip("- ")
            # 重新从完整文本获取 remainder
            series_clean = result["series"]
            if raw.startswith(series_clean):
                remainder = raw[len(series_clean):].strip()
            else:
                remainder = raw.replace(series_clean, "", 1).strip()
            remainder = _expand_sizes(remainder)
            # 再搜一次 CPU
            cpu_m = CPU_PATTERN.search(remainder)
            if cpu_m:
                result["cpu"] = cpu_m.group(0).strip().upper()
                remainder = remainder[:cpu_m.start()] + remainder[cpu_m.end():]

    # ---- 4. 提取内存 (XG 或 XGB) ----
    # 跳过显存 8G（紧跟 5060/5070 的通常是显存）
    # 先标记并移除显存
    remainder = re.sub(r'\b8G\s+(5060|5070|4060|4070)', r'VRAM_\1', remainder)
    remainder = re.sub(r'\b(8G|16G)\s+(5060|5070|4060|4070)', lambda m: f'VRAM_{m.group(2)}' if m.group(1) == '8G' else m.group(0), remainder)

    ram_m = re.search(r'\b(\d+)\s*[Gg][Bb]?\b', remainder)
    if ram_m:
        result["ram"] = ram_m.group(1) + "G"
        remainder = remainder.replace(ram_m.group(0), "", 1)

    # ---- 5. 提取硬盘，优先 T/TB，再取剩余的 G/GB ----
    for unit, pattern in (("T", r'\b(\d+)\s*[Tt][Bb]?\b'), ("G", r'\b(\d+)\s*[Gg][Bb]?\b')):
        storage_m = re.search(pattern, remainder)
        if storage_m:
            result["storage"] = storage_m.group(1) + unit
            remainder = remainder.replace(storage_m.group(0), "", 1)
            break

    # ---- 6. 提取显卡 ----
    gpu_m = re.search(r'(\d+)\s*([45]0\d{1,2})', remainder)
    if gpu_m:
        result["gpu"] = gpu_m.group(1) + gpu_m.group(2)
        remainder = remainder.replace(gpu_m.group(0), "", 1)
    elif re.search(r'(集成|集显)', remainder):
        result["gpu"] = "集成"
        remainder = re.sub(r'(集成|集显)', "", remainder)
    else:
        gpu_m = re.search(r'(RTX\s*\d+|GTX\s*\d+)', remainder, re.IGNORECASE)
        if gpu_m:
            result["gpu"] = gpu_m.group(0).strip()
            remainder = remainder.replace(gpu_m.group(0), "", 1)

    # ---- 7. 提取屏幕尺寸 ----
    screen_m = re.search(r'\b(\d{2}(?:\.\d)?)\s*(?:英寸|寸|屏)?(?:\s|$)', remainder)
    if screen_m:
        val = screen_m.group(1)
        if 10 <= float(val) <= 18:  # 合理的笔记本屏幕尺寸
            result["screen"] = val
            remainder = remainder.replace(screen_m.group(0), "", 1)

    # ---- 8. 剩余作为备注 ----
    remainder = remainder.strip()
    remainder = re.sub(r'\s+', ' ', remainder)
    note = remainder.strip()
    # 过滤掉纯数字/纯标点的残余
    if note and not re.match(r'^[\s\-_\.\,\/]+$', note) and len(note) < 40:
        result["note"] = note
    elif note and len(note) >= 40:
        result["note"] = note[:40]

    return result


def preview_parse(filepath):
    """预览解析结果，返回表格数据用于展示"""
    products = parse_word_pricelist(filepath)
    fields = ("series", "cpu", "ram", "storage", "gpu", "screen", "note")
    rows = [[product.get(field, "") for field in fields] for product in products]
    return rows, products
