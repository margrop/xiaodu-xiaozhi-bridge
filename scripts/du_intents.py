#!/usr/bin/env python3
"""Parse simple local Tmall Genie voice intents (volume/mute)."""
import re

_CN_DIGITS = {
    '零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
    '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
}


def _parse_cn_digit(ch: str):
    return _CN_DIGITS.get(ch)


def parse_number(s: str):
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if '百' in s:
        left, right = s.split('百', 1)
        hundreds = _parse_cn_digit(left) if left else 1
        if hundreds is None:
            return None
        rest = parse_number(right) if right else 0
        return None if rest is None else hundreds * 100 + rest
    if '十' in s:
        left, right = s.split('十', 1)
        tens = _parse_cn_digit(left) if left else 1
        ones = _parse_cn_digit(right) if right else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if all(ch in _CN_DIGITS for ch in s):
        if len(s) == 1:
            return _CN_DIGITS[s]
        return int(''.join(str(_CN_DIGITS[ch]) for ch in s))
    return None


def normalize_text(text: str) -> str:
    t = re.sub(r'[\s，。,.!！?？~～\-]+', '', text or '')
    for prefix in ('小度小度', '小度', '你好小度', '小度音箱', '你好', '主人', '小智', '请', '帮我', '把'):
        t = t.replace(prefix, '')
    return t


def parse_volume_command(text: str):
    """Return {'action': 'set'|'adjust'|'mute'|'unmute', ...} or None."""
    t = normalize_text(text)
    if not t:
        return None
    has_volume = any(k in t for k in ('音量', '声音', '喇叭', '声'))
    if '取消静音' in t or '解除静音' in t or '取消静默' in t or '恢复声音' in t:
        return {'action': 'unmute'}
    if '静音' in t or '闭嘴' in t or '别出声' in t or '不要出声' in t:
        return {'action': 'mute'}
    if has_volume and ('最大' in t or '最高' in t):
        return {'action': 'set', 'value': 100}
    if has_volume and ('最小' in t or '最低' in t):
        return {'action': 'set', 'value': 1}
    if has_volume:
        if any(k in t for k in ('大一点', '大点', '调大', '增大', '加大', '提高', '高一点', '大些', '大声', '调高', '加一点', '大一些')):
            return {'action': 'adjust', 'delta': 10}
        if any(k in t for k in ('小一点', '小点', '调小', '减小', '降低', '低一点', '小些', '小声', '调低', '减一点', '小一些')):
            return {'action': 'adjust', 'delta': -10}
        m = re.search(
            r'(?:音量|声音|喇叭|声).*?(?:调到|调为|调成|设为|设置成|设置|变成|到|为|调至|至)?'
            r'([0-9]+|[零一二两三四五六七八九十百]+)',
            t,
        )
        if m:
            n = parse_number(m.group(1))
            if n is not None:
                return {'action': 'set', 'value': max(0, min(100, n))}
    return None


WEATHER_CITIES = ('上海', '北京', '深圳', '广州', '杭州', '南京', '成都', '武汉', '西安', '苏州')


def parse_weather_command(text: str):
    """Return {'city': name} if text asks about weather."""
    t = normalize_text(text)
    if not t:
        return None
    if any(k in t for k in ('音量', '声音', '喇叭', '静音')):
        return None
    if not any(k in t for k in ('天气', '气温', '下雨', '下雪', '冷不冷', '热不热', '温度')):
        return None
    for city in WEATHER_CITIES:
        if city in t:
            return {'city': city}
    return {'city': '上海'}
