#!/usr/bin/env python3
import argparse
import os
import re
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path

OFFICIAL_URL = "https://actff1.web.sdo.com/project/160810event/page4_2.html"
DEFAULT_HTML_PATH = Path(__file__).resolve().with_name("伤害计算表V5.html")
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
DEFAULT_JOBS_RE = re.compile(
    r"(?P<prefix>\blet\s+defaultJobs\s*=\s*\[)(?P<body>.*?)(?P<suffix>\];)",
    re.DOTALL,
)
JOB_RE = re.compile(r'\{\s*name:"(?P<name>[^"]+)"[^{}]*\}')
SYNC_DATE_RE = re.compile(
    r'(?P<prefix><time id="correctionSyncDate" datetime=")[^"]+(?P<middle>">)[^<]+(?P<suffix></time>)'
)


class SyncError(Exception):
    pass


class DamageTableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            self.row.append(text)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


def parse_correction_value(text, job_name, column):
    value = unicodedata.normalize("NFKC", text).strip()
    value = value.replace("−", "-").replace("–", "-").replace("—", "-")
    if value == "-":
        return Decimal("0")
    match = re.fullmatch(r"(?P<number>" + NUMBER + r")%", value)
    if not match:
        raise SyncError(
            "官网数值格式异常：{} / {} = {!r}".format(job_name, column, text)
        )
    try:
        return Decimal(match.group("number")) / Decimal("100")
    except InvalidOperation as exc:
        raise SyncError(
            "官网数值无法解析：{} / {} = {!r}".format(job_name, column, text)
        ) from exc


def extract_official_corrections(html):
    parser = DamageTableParser()
    parser.feed(html)
    for table in parser.tables:
        for header_index, row in enumerate(table):
            headers = [re.sub(r"\s+", "", cell) for cell in row]
            required = {"特职", "给予伤害", "受到伤害"}
            if not required.issubset(headers):
                continue
            name_index = headers.index("特职")
            give_index = headers.index("给予伤害")
            take_index = headers.index("受到伤害")
            corrections = {}
            for data_row in table[header_index + 1 :]:
                if not data_row or not any(data_row):
                    continue
                if len(data_row) <= max(name_index, give_index, take_index):
                    raise SyncError("官网伤害修正表存在不完整的行：{!r}".format(data_row))
                name = data_row[name_index].strip()
                if not name:
                    raise SyncError("官网伤害修正表存在空职业名")
                if name in corrections:
                    raise SyncError("官网伤害修正表存在重复职业：{}".format(name))
                corrections[name] = {
                    "give": parse_correction_value(data_row[give_index], name, "给予伤害"),
                    "take": parse_correction_value(data_row[take_index], name, "受到伤害"),
                }
            if not corrections:
                raise SyncError("官网伤害修正表没有职业数据")
            return corrections
    raise SyncError("未找到包含“特职、给予伤害、受到伤害”的官网表格")


def replace_field(job_text, field, value):
    pattern = re.compile(r"(?P<prefix>\b" + field + r"\s*:\s*)" + NUMBER)
    matches = list(pattern.finditer(job_text))
    if len(matches) != 1:
        raise SyncError("内置职业字段数量异常：{}".format(job_text.strip()))
    return pattern.sub(lambda match: match.group("prefix") + value, job_text, count=1)


def update_default_jobs(html, corrections):
    default_jobs_match = DEFAULT_JOBS_RE.search(html)
    if not default_jobs_match:
        raise SyncError("未找到 HTML 中的 defaultJobs 数组")
    body = default_jobs_match.group("body")
    jobs = list(JOB_RE.finditer(body))
    if not jobs:
        raise SyncError("defaultJobs 中没有可识别的职业")

    local_names = [match.group("name") for match in jobs]
    if len(local_names) != len(set(local_names)):
        raise SyncError("defaultJobs 中存在重复职业")
    local_set = set(local_names)
    official_set = set(corrections)
    if local_set != official_set:
        missing = sorted(local_set - official_set)
        added = sorted(official_set - local_set)
        details = []
        if missing:
            details.append("官网缺失：{}".format("、".join(missing)))
        if added:
            details.append("官网新增：{}".format("、".join(added)))
        raise SyncError("官网与内置职业名单不一致（{}），未修改文件".format("；".join(details)))

    changes = []

    def update_job(match):
        job_text = match.group(0)
        name = match.group("name")
        values = corrections[name]
        updated = job_text
        change = {"name": name}
        for field in ("give", "take"):
            field_match = re.search(r"\b" + field + r"\s*:\s*(" + NUMBER + r")", job_text)
            if not field_match:
                raise SyncError("内置职业缺少 {} 字段：{}".format(field, name))
            old_value = Decimal(field_match.group(1))
            new_value = values[field]
            change["old_" + field] = old_value
            change["new_" + field] = new_value
            if old_value != new_value:
                updated = replace_field(updated, field, format_decimal(new_value))
        if updated != job_text:
            changes.append(change)
        return updated

    updated_body = JOB_RE.sub(update_job, body)
    if not changes:
        return html, changes
    updated_html = (
        html[: default_jobs_match.start()]
        + default_jobs_match.group("prefix")
        + updated_body
        + default_jobs_match.group("suffix")
        + html[default_jobs_match.end() :]
    )
    return updated_html, changes


def update_sync_date(html, sync_date):
    updated, count = SYNC_DATE_RE.subn(
        lambda match: match.group("prefix")
        + sync_date
        + match.group("middle")
        + sync_date
        + match.group("suffix"),
        html,
        count=1,
    )
    if count != 1:
        raise SyncError("未找到唯一的 correctionSyncDate 同步日期标记")
    return updated


def format_decimal(value):
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def fetch_official_page(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(charset)
    except (urllib.error.URLError, UnicodeError) as exc:
        raise SyncError("官网页面获取或解码失败：{}".format(exc)) from exc


def write_atomic(path, content):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=str(path.parent),
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(content)
            temporary_path = Path(temporary.name)
        os.chmod(str(temporary_path), path.stat().st_mode)
        os.replace(str(temporary_path), str(path))
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def main():
    parser = argparse.ArgumentParser(description="从 FF14 官网同步纷争前线职业伤害补正")
    parser.add_argument("--file", type=Path, default=DEFAULT_HTML_PATH, help="要更新的 HTML 文件")
    parser.add_argument("--url", default=OFFICIAL_URL, help="官网伤害修正页面地址")
    args = parser.parse_args()
    path = args.file.resolve()

    try:
        html = path.read_bytes().decode("utf-8")
        official_html = fetch_official_page(args.url)
        corrections = extract_official_corrections(official_html)
        updated_html, changes = update_default_jobs(html, corrections)
        if not changes:
            print("核对完成：{} 个职业的伤害补正均无变化，未修改文件。".format(len(corrections)))
            return 0
        updated_html = update_sync_date(updated_html, date.today().isoformat())
        write_atomic(path, updated_html)
    except (OSError, UnicodeError, SyncError) as exc:
        print("同步失败：{}".format(exc), file=sys.stderr)
        return 1

    print("已同步 {} 个职业的伤害补正：".format(len(changes)))
    for change in changes:
        print(
            "- {name}: 给予伤害 {old_give} → {new_give}；受到伤害 {old_take} → {new_take}".format(
                **change
            )
        )
    print("已更新：{}".format(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
