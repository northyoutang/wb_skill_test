"""Read local JSON without putting credentials or input fragments in errors."""
import json
import re


def _hint(error):
    text, pos = error.doc, error.pos
    if not text.strip():
        return '文件为空，请恢复完整文件'
    if re.search(r'^(?:<<<<<<< |=======\s*$|>>>>>>> )', text, re.M):
        return '发现 Git 合并冲突标记，请保留本机配置并解决冲突'
    if text[pos:pos+1] in ('，', '：', '“', '”', '‘', '’', "'"):
        return '请使用英文半角逗号、冒号和双引号'
    if ('trailing comma' in error.msg.lower() or
            (text[:pos].rstrip().endswith(',') and text[pos:pos+1] in ('}', ']'))):
        return '请删除最后一项后面多余的逗号'
    if pos == len(text):
        return '文件可能不完整，请检查末尾是否缺值、右花括号或右方括号'
    if error.msg.startswith('Unterminated string'):
        return '字符串缺少结束双引号'
    if error.msg.startswith('Invalid control character'):
        return '字符串中有换行或控制字符，请检查上一处双引号'
    if error.msg.startswith('Invalid \\'):
        return '转义符无效，路径中的反斜杠需要写两次'
    return {
        "Expecting ',' delimiter": '请检查前一项末尾是否缺英文逗号，或字符串内是否有未转义的双引号',
        "Expecting ':' delimiter": '字段名后缺少英文冒号',
        'Expecting property name enclosed in double quotes': '字段名须用英文双引号包住，JSON 不支持注释',
        'Expecting value': '缺少有效的值，字符串须用英文双引号包住，布尔值使用 true 或 false',
        'Extra data': '文件末尾有多余内容，请只保留一个完整的 JSON 值',
    }.get(error.msg, '请检查此处的 JSON 格式')


def read(path):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except json.JSONDecodeError as exc:
        location = f'{path.name} 第 {exc.lineno} 行，第 {exc.colno} 列'
        raise ValueError(f'{location}，{_hint(exc)}。') from None
    except UnicodeDecodeError:
        raise ValueError(f'{path.name} 编码错误，请用原编码打开并另存为 UTF-8。') from None
    except FileNotFoundError:
        raise ValueError(f'找不到 {path.name}，请检查工程文件是否完整。') from None
    except PermissionError:
        raise ValueError(f'无法读取 {path.name}，请检查访问权限和文件占用。') from None
