"""StashDB 演员字段的中文标签（docs/90 §13.3）。

只做「值 → 中文」的纯函数，零依赖、不发请求：演员详情页的所有枚举翻译都在这里，
前端不再维护第二份对照表（旧代理用 userscript 在页面里替换文本，本项目是自己渲染，
所以翻译必须落在后端这一处）。

键与上游 GraphQL 枚举**逐字一致**（2026-12 实测 stashdb.org 的枚举值）：
GenderEnum / EthnicityEnum / HairColorEnum / EyeColorEnum / BreastTypeEnum。
未知值原样返回——上游加新枚举时页面上会直接出现英文，不会变成空白。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

# ---------------------------------------------------------------- 对照表

# ISO 3166-1 alpha-2 → 简体中文（CLDR zh-Hans 全量表；HK/MO/PS 按中文习惯简化）。
# stash-box 的 Performer.country 存的就是 alpha-2 码（实测 US/JP/CZ…）。
COUNTRY_ZH: Dict[str, str] = {
    "AC": "阿森松岛", "AD": "安道尔", "AE": "阿拉伯联合酋长国", "AF": "阿富汗", "AG": "安提瓜和巴布达",
    "AI": "安圭拉", "AL": "阿尔巴尼亚", "AM": "亚美尼亚", "AO": "安哥拉", "AQ": "南极洲",
    "AR": "阿根廷", "AS": "美属萨摩亚", "AT": "奥地利", "AU": "澳大利亚", "AW": "阿鲁巴",
    "AX": "奥兰群岛", "AZ": "阿塞拜疆", "BA": "波斯尼亚和黑塞哥维那", "BB": "巴巴多斯", "BD": "孟加拉国",
    "BE": "比利时", "BF": "布基纳法索", "BG": "保加利亚", "BH": "巴林", "BI": "布隆迪",
    "BJ": "贝宁", "BL": "圣巴泰勒米", "BM": "百慕大", "BN": "文莱", "BO": "玻利维亚",
    "BQ": "荷属加勒比区", "BR": "巴西", "BS": "巴哈马", "BT": "不丹", "BV": "布韦岛",
    "BW": "博茨瓦纳", "BY": "白俄罗斯", "BZ": "伯利兹", "CA": "加拿大", "CC": "科科斯（基林）群岛",
    "CD": "刚果（金）", "CF": "中非共和国", "CG": "刚果（布）", "CH": "瑞士", "CI": "科特迪瓦",
    "CK": "库克群岛", "CL": "智利", "CM": "喀麦隆", "CN": "中国", "CO": "哥伦比亚",
    "CP": "克利珀顿岛", "CQ": "萨克岛", "CR": "哥斯达黎加", "CU": "古巴", "CV": "佛得角",
    "CW": "库拉索", "CX": "圣诞岛", "CY": "塞浦路斯", "CZ": "捷克", "DE": "德国",
    "DG": "迪戈加西亚岛", "DJ": "吉布提", "DK": "丹麦", "DM": "多米尼克", "DO": "多米尼加共和国",
    "DZ": "阿尔及利亚", "EA": "休达及梅利利亚", "EC": "厄瓜多尔", "EE": "爱沙尼亚", "EG": "埃及",
    "EH": "西撒哈拉", "ER": "厄立特里亚", "ES": "西班牙", "ET": "埃塞俄比亚", "EU": "欧盟",
    "EZ": "欧元区", "FI": "芬兰", "FJ": "斐济", "FK": "福克兰群岛", "FM": "密克罗尼西亚",
    "FO": "法罗群岛", "FR": "法国", "GA": "加蓬", "GB": "英国", "GD": "格林纳达",
    "GE": "格鲁吉亚", "GF": "法属圭亚那", "GG": "根西岛", "GH": "加纳", "GI": "直布罗陀",
    "GL": "格陵兰", "GM": "冈比亚", "GN": "几内亚", "GP": "瓜德罗普", "GQ": "赤道几内亚",
    "GR": "希腊", "GS": "南乔治亚和南桑威奇群岛", "GT": "危地马拉", "GU": "关岛", "GW": "几内亚比绍",
    "GY": "圭亚那", "HK": "香港", "HM": "赫德岛和麦克唐纳群岛", "HN": "洪都拉斯", "HR": "克罗地亚",
    "HT": "海地", "HU": "匈牙利", "IC": "加纳利群岛", "ID": "印度尼西亚", "IE": "爱尔兰",
    "IL": "以色列", "IM": "马恩岛", "IN": "印度", "IO": "英属印度洋领地", "IQ": "伊拉克",
    "IR": "伊朗", "IS": "冰岛", "IT": "意大利", "JE": "泽西岛", "JM": "牙买加",
    "JO": "约旦", "JP": "日本", "KE": "肯尼亚", "KG": "吉尔吉斯斯坦", "KH": "柬埔寨",
    "KI": "基里巴斯", "KM": "科摩罗", "KN": "圣基茨和尼维斯", "KP": "朝鲜", "KR": "韩国",
    "KW": "科威特", "KY": "开曼群岛", "KZ": "哈萨克斯坦", "LA": "老挝", "LB": "黎巴嫩",
    "LC": "圣卢西亚", "LI": "列支敦士登", "LK": "斯里兰卡", "LR": "利比里亚", "LS": "莱索托",
    "LT": "立陶宛", "LU": "卢森堡", "LV": "拉脱维亚", "LY": "利比亚", "MA": "摩洛哥",
    "MC": "摩纳哥", "MD": "摩尔多瓦", "ME": "黑山", "MF": "法属圣马丁", "MG": "马达加斯加",
    "MH": "马绍尔群岛", "MK": "北马其顿", "ML": "马里", "MM": "缅甸", "MN": "蒙古",
    "MO": "澳门", "MP": "北马里亚纳群岛", "MQ": "马提尼克", "MR": "毛里塔尼亚", "MS": "蒙特塞拉特",
    "MT": "马耳他", "MU": "毛里求斯", "MV": "马尔代夫", "MW": "马拉维", "MX": "墨西哥",
    "MY": "马来西亚", "MZ": "莫桑比克", "NA": "纳米比亚", "NC": "新喀里多尼亚", "NE": "尼日尔",
    "NF": "诺福克岛", "NG": "尼日利亚", "NI": "尼加拉瓜", "NL": "荷兰", "NO": "挪威",
    "NP": "尼泊尔", "NR": "瑙鲁", "NU": "纽埃", "NZ": "新西兰", "OM": "阿曼",
    "PA": "巴拿马", "PE": "秘鲁", "PF": "法属波利尼西亚", "PG": "巴布亚新几内亚", "PH": "菲律宾",
    "PK": "巴基斯坦", "PL": "波兰", "PM": "圣皮埃尔和密克隆群岛", "PN": "皮特凯恩群岛", "PR": "波多黎各",
    "PS": "巴勒斯坦", "PT": "葡萄牙", "PW": "帕劳", "PY": "巴拉圭", "QA": "卡塔尔",
    "QO": "大洋洲边远群岛", "RE": "留尼汪", "RO": "罗马尼亚", "RS": "塞尔维亚", "RU": "俄罗斯",
    "RW": "卢旺达", "SA": "沙特阿拉伯", "SB": "所罗门群岛", "SC": "塞舌尔", "SD": "苏丹",
    "SE": "瑞典", "SG": "新加坡", "SH": "圣赫勒拿", "SI": "斯洛文尼亚", "SJ": "斯瓦尔巴和扬马延",
    "SK": "斯洛伐克", "SL": "塞拉利昂", "SM": "圣马力诺", "SN": "塞内加尔", "SO": "索马里",
    "SR": "苏里南", "SS": "南苏丹", "ST": "圣多美和普林西比", "SV": "萨尔瓦多", "SX": "荷属圣马丁",
    "SY": "叙利亚", "SZ": "斯威士兰", "TA": "特里斯坦-达库尼亚群岛", "TC": "特克斯和凯科斯群岛", "TD": "乍得",
    "TF": "法属南部领地", "TG": "多哥", "TH": "泰国", "TJ": "塔吉克斯坦", "TK": "托克劳",
    "TL": "东帝汶", "TM": "土库曼斯坦", "TN": "突尼斯", "TO": "汤加", "TR": "土耳其",
    "TT": "特立尼达和多巴哥", "TV": "图瓦卢", "TW": "台湾", "TZ": "坦桑尼亚", "UA": "乌克兰",
    "UG": "乌干达", "UM": "美国本土外小岛屿", "UN": "联合国", "US": "美国", "UY": "乌拉圭",
    "UZ": "乌兹别克斯坦", "VA": "梵蒂冈", "VC": "圣文森特和格林纳丁斯", "VE": "委内瑞拉", "VG": "英属维尔京群岛",
    "VI": "美属维尔京群岛", "VN": "越南", "VU": "瓦努阿图", "WF": "瓦利斯和富图纳", "WS": "萨摩亚",
    "XA": "伪地区", "XB": "伪双向语言地区", "XK": "科索沃", "YE": "也门", "YT": "马约特",
    "ZA": "南非", "ZM": "赞比亚", "ZW": "津巴布韦", "ZZ": "未知地区",
}

GENDER_ZH: Dict[str, str] = {
    "FEMALE": "女",
    "MALE": "男",
    "TRANSGENDER_FEMALE": "跨性别女",
    "TRANSGENDER_MALE": "跨性别男",
    "INTERSEX": "间性",
    "NON_BINARY": "非二元",
}
GENDER_ICON: Dict[str, str] = {
    "FEMALE": "♀️",
    "MALE": "♂️",
    "TRANSGENDER_FEMALE": "⚧️",
    "TRANSGENDER_MALE": "⚧️",
    "INTERSEX": "⚧️",
    "NON_BINARY": "⚧️",
}

ETHNICITY_ZH: Dict[str, str] = {
    "CAUCASIAN": "白人",
    "BLACK": "黑人",
    "ASIAN": "亚洲",
    "INDIAN": "印度",
    "LATIN": "拉丁",
    "MIDDLE_EASTERN": "中东",
    "MIXED": "混血",
    "OTHER": "其他",
}

HAIR_ZH: Dict[str, str] = {
    "BLONDE": "金发",
    "BRUNETTE": "深棕",
    "BLACK": "黑发",
    "RED": "红发",
    "AUBURN": "红棕",
    "GREY": "灰发",
    "WHITE": "白发",
    "BALD": "光头",
    "VARIOUS": "多变",
    "OTHER": "其他",
}

EYE_ZH: Dict[str, str] = {
    "BLUE": "蓝色",
    "BROWN": "棕色",
    "GREY": "灰色",
    "GREEN": "绿色",
    "HAZEL": "榛色",
    "RED": "红色",
}

BREAST_ZH: Dict[str, str] = {
    "NATURAL": "天然",
    "FAKE": "假体",
    "NA": "未标注",
}


# ---------------------------------------------------------------- 纯函数

def label(table: Dict[str, str], value: Any) -> str:
    """按对照表翻译；空值给空串，未知值原样返回（不静默丢信息）。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return table.get(text, text)


def country_label(code: Any) -> str:
    return label(COUNTRY_ZH, str(code).upper() if code else "")


def gender_label(gender: Any) -> str:
    return label(GENDER_ZH, gender)


def gender_icon(gender: Any) -> str:
    return label(GENDER_ICON, gender)


def height_text(height: Any) -> str:
    """身高 → `160 厘米`；0/空给空串（0 = 上游「没填」，不是 0 厘米）。"""
    try:
        value = int(height)
    except (TypeError, ValueError):
        return ""
    return f"{value} 厘米" if value > 0 else ""


def career_text(start: Any, end: Any) -> str:
    """从业年份 → `2010 年至今` / `2005–2015 年` / `至 2015 年` / 空串。"""
    first = _year(start)
    last = _year(end)
    if first and last:
        return f"{first}–{last} 年"
    if first:
        return f"{first} 年至今"
    if last:
        return f"至 {last} 年"
    return ""


def _year(value: Any) -> str:
    try:
        year = int(value)
    except (TypeError, ValueError):
        return ""
    return str(year) if year > 0 else ""


def measurements_text(band: Any, cup: Any, waist: Any, hip: Any) -> str:
    """三围 → `32A-24-34`；缺项用 ?/?? 占位，全缺给空串（与上游 formatMeasurements 同口径）。"""
    band_text = _int_text(band)
    cup_text = str(cup).strip() if cup else ""
    waist_text = _int_text(waist)
    hip_text = _int_text(hip)
    if not any((band_text, cup_text, waist_text, hip_text)):
        return ""
    bust = f"{band_text or '?'}{cup_text or '?'}"
    return f"{bust}-{waist_text or '??'}-{hip_text or '??'}"


def _int_text(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return ""
    return str(number) if number > 0 else ""


def body_mod_text(items: Optional[Iterable[Any]]) -> str:
    """纹身/穿孔 → `背部右侧肩胛：汉字，左肩：“XXX”`；只有位置时只写位置。"""
    parts: list[str] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        location = str(item.get("location") or "").strip()
        description = str(item.get("description") or "").strip()
        if location and description:
            parts.append(f"{location}：{description}")
        elif location or description:
            parts.append(location or description)
    return "，".join(parts)


__all__ = [
    "COUNTRY_ZH", "GENDER_ZH", "GENDER_ICON", "ETHNICITY_ZH", "HAIR_ZH",
    "EYE_ZH", "BREAST_ZH", "label", "country_label", "gender_label",
    "gender_icon", "height_text", "career_text", "measurements_text",
    "body_mod_text",
]
