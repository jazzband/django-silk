import io

from silk.config import SilkyConfig

__author__ = 'mtford'

MAX_SOURCE_CHARS = 2 * 1024 * 1024


def _code(file_path, line_num, end_line_num=None):
    """(lines in the block, about ten lines either side) from a source file; ([], []) when it cannot be read.

    Paths come from recorded tracebacks and profiles, which may name files that are absent or
    unreadable on this host, so the read is bounded and failures are not errors.
    """
    line_num = int(line_num)
    if not end_line_num:
        end_line_num = line_num
    end_line_num = int(end_line_num)
    try:
        with open(file_path, encoding='utf-8') as f:
            text = f.read(MAX_SOURCE_CHARS)
    except (OSError, UnicodeDecodeError, ValueError):
        return [], []
    actual_line = []
    lines = ''
    r = range(max(0, line_num - 10), line_num + 10)
    for i, line in enumerate(io.StringIO(text)):
        if i in r:
            lines += line
        if i + 1 in range(line_num, end_line_num + 1):
            actual_line.append(line)
    code = lines.split('\n')
    return actual_line, code


def _code_context(file_path, line_num, end_line_num=None, prefix=''):
    actual_line, code = _code(file_path, line_num, end_line_num)
    return {
        prefix + 'code': code,
        prefix + 'file_path': file_path,
        prefix + 'line_num': line_num,
        prefix + 'actual_line': actual_line
    }


def _should_display_file_name(file_name):
    for ignored_file in SilkyConfig().SILKY_IGNORE_FILES:
        if ignored_file in file_name:
            return False
    return True
