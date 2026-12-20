"""Read pilot labels and append local result tabs without rewriting the existing sheets."""

import argparse
import io
import os
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from xml.dom import minidom
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from xlsxwriter import Workbook


SHEET_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
DOC_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
TYPES_NS = 'http://schemas.openxmlformats.org/package/2006/content-types'
WORKBOOK = 'xl/workbook.xml'
RELS = 'xl/_rels/workbook.xml.rels'
TYPES = '[Content_Types].xml'
# Keep the old ICL comparisons on their original five scales. The workbook reader also accepts the new class.
SCORES = {'profanity': 1, 'negative_intensity': 3, 'spam': 1, 'harassment': 3, 'politics': 2}
REVIEW_SCORES = {**SCORES, 'identity_attack': 3}


def new_xlsx(value: str) -> Path:
    path = Path(value)
    if path.suffix.lower() != '.xlsx' or path.exists() or not path.parent.is_dir():
        raise argparse.ArgumentTypeError('нужен новый XLSX в существующем каталоге')
    return path


@dataclass(frozen=True)
class PilotRow:
    id: str
    text: str
    labels: dict[str, int]
    excluded: str | None = None


def _strings(book: ZipFile) -> list[str]:
    if 'xl/sharedStrings.xml' not in book.namelist():
        return []
    return [''.join(t.text or '' for t in entry.findall(f'.//{{{SHEET_NS}}}t'))
            for entry in ET.fromstring(book.read('xl/sharedStrings.xml'))]


def _table(book: ZipFile, path: str, shared: list[str]) -> dict[str, dict[str, str]]:
    tag = '{' + SHEET_NS + '}'
    rows = ET.fromstring(book.read(path)).findall(f'{tag}sheetData/{tag}row')
    if not rows:
        raise ValueError('Один из листов разметки пуст')

    def values(row):
        result = {}
        for cell in row.findall(f'{tag}c'):
            if cell.find(f'{tag}f') is not None:
                continue  # Manual values only, never cached formula results.
            col = re.sub(r'\d+$', '', cell.get('r', ''))
            kind = cell.get('t', 'n')
            value = cell.findtext(f'{tag}v')
            if kind == 's' and value is not None:
                value = shared[int(value)]
            elif kind == 'inlineStr':
                value = ''.join(t.text or '' for t in cell.findall(f'{tag}is//{tag}t'))
            elif kind not in ('n', 'str'):
                continue
            if value is not None:
                result[col] = value
        return result

    header = values(rows[0])
    if not {'ID', 'Текст реплики'} <= set(header.values()):
        raise ValueError('На листе не найдены ID и текст реплики')
    result = {}
    for row in rows[1:]:
        cells = {header[col]: value for col, value in values(row).items() if col in header}
        key = cells.get('ID', '').strip()
        if key:
            if key in result:
                raise ValueError('На листе есть повторяющиеся ID')
            result[key] = cells
    return result


def load_pilot(path: Path, *, allow_ellipsis_variant: bool = False) -> list[PilotRow]:
    rows, _ = load_review(path, allow_ellipsis_variant=allow_ellipsis_variant)
    return rows


def load_review(
    path: Path, *, allow_ellipsis_variant: bool = False,
) -> tuple[list[PilotRow], dict[str, dict[str, str]]]:
    with ZipFile(path) as book:
        targets = {item.attrib['Id']: item.attrib['Target'] for item in ET.fromstring(book.read(RELS))}
        sheets = {sheet.attrib['name']: targets[sheet.attrib[f'{{{DOC_REL}}}id']]
                  for sheet in ET.fromstring(book.read(WORKBOOK)).findall(f'.//{{{SHEET_NS}}}sheet')}
        shared = _strings(book)
        tables = []
        for name in ('Разметка', 'Сверка'):
            if name not in sheets:
                raise ValueError('Нужны листы «Разметка» и «Сверка»')
            target = sheets[name]
            part = target.lstrip('/') if target.startswith('/') else posixpath.normpath(f'xl/{target}')
            tables.append(_table(book, part, shared))
    annotated, compared = tables
    result = []
    for key in dict.fromkeys((*annotated, *compared)):
        manual = annotated.get(key, {})
        comparison = compared.get(key, {})
        text = manual.get('Текст реплики', '')
        labels = {}
        for name, maximum in REVIEW_SCORES.items():
            a = manual.get(name, '').strip()
            b = comparison.get(f'Разметчик · {name}', '').strip()
            label = a or b
            if (not a or not b or a == b) and label in {str(n) for n in range(maximum + 1)}:
                labels[name] = int(label)
        comparison_text = comparison.get('Текст реплики', '')
        same_text = text == comparison_text or (
            allow_ellipsis_variant and text.replace('…', '...') == comparison_text.replace('…', '...')
        )
        if not text or not same_text:
            excluded = 'тексты листов не совпадают'
        elif manual.get('skip_reason', '').strip() or comparison.get('Разметчик · skip_reason', '').strip():
            excluded = 'помечено к пропуску'
        elif not labels:
            excluded = 'нет ручных оценок'
        else:
            excluded = None
        result.append(PilotRow(key, text, labels, excluded))
    return result, compared


def result_sheets(tables: dict[str, list[list]], *, detail: str) -> dict[str, bytes]:
    buffer = io.BytesIO()
    options = {'constant_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False}
    with Workbook(buffer, options) as book:
        for name, values in tables.items():
            sheet = book.add_worksheet(name)
            if name == detail:
                sheet.freeze_panes(1, 2)
                sheet.autofilter(0, 0, len(values) - 1, len(values[0]) - 1)
                sheet.set_column(0, 0, 15)
                sheet.set_column(1, 1, 52)
                sheet.set_column(2, len(values[0]) - 1, 24)
            else:
                sheet.set_column(0, 0, 32)
                sheet.set_column(1, 1, 42)
                sheet.set_column(2, 15, 20)
            for index, row in enumerate(values):
                sheet.write_row(index, 0, row)
    with ZipFile(buffer) as book:
        return {name: book.read(f'xl/worksheets/sheet{i}.xml') for i, name in enumerate(tables, 1)}


def append_sheets(source: Path, output: Path, sheets: dict[str, bytes]) -> None:
    # Keep untouched workbook parts byte-for-byte; the output is always a new file.
    with ZipFile(source) as book:
        if any(name.startswith('_xmlsignatures/') for name in book.namelist()):
            raise ValueError('Подписанные книги не поддерживаются')
        workbook = minidom.parseString(book.read(WORKBOOK))
        relationships = minidom.parseString(book.read(RELS))
        content_types = minidom.parseString(book.read(TYPES))
        catalog = workbook.getElementsByTagNameNS(SHEET_NS, 'sheets')[0]
        existing = catalog.getElementsByTagNameNS(SHEET_NS, 'sheet')
        if {s.getAttribute('name').casefold() for s in existing} & {name.casefold() for name in sheets}:
            raise ValueError('В книге уже есть лист результатов ICL')
        sheet_id = max(int(item.getAttribute('sheetId')) for item in existing)
        parts = set(book.namelist())
        relations = {r.getAttribute('Id') for r in relationships.getElementsByTagNameNS(PKG_REL, 'Relationship')}
        new_parts = {}
        for name, data in sheets.items():
            sheet_id += 1
            suffix = sheet_id
            while f'xl/worksheets/sheet{suffix}.xml' in parts or f'rId{suffix}' in relations:
                suffix += 1
            part = f'xl/worksheets/sheet{suffix}.xml'
            relation_id = f'rId{suffix}'
            new_parts[part] = data.replace(b' tabSelected="1"', b'')
            parts.add(part)
            relations.add(relation_id)

            sheet = workbook.createElementNS(SHEET_NS, 'sheet')
            sheet.setAttribute('name', name)
            sheet.setAttribute('sheetId', str(sheet_id))
            sheet.setAttributeNS(DOC_REL, 'r:id', relation_id)
            catalog.appendChild(sheet)
            relationship = relationships.createElementNS(PKG_REL, 'Relationship')
            relationship.setAttribute('Id', relation_id)
            relationship.setAttribute('Type', f'{DOC_REL}/worksheet')
            relationship.setAttribute('Target', part.removeprefix('xl/'))
            relationships.documentElement.appendChild(relationship)
            part_type = content_types.createElementNS(TYPES_NS, 'Override')
            part_type.setAttribute('PartName', f'/{part}')
            part_type.setAttribute('ContentType', 'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml')
            content_types.documentElement.appendChild(part_type)
        changed = {WORKBOOK: workbook.toxml(encoding='UTF-8'), RELS: relationships.toxml(encoding='UTF-8'),
                   TYPES: content_types.toxml(encoding='UTF-8')}
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            with ZipFile(handle, mode='w', compression=ZIP_DEFLATED) as result:
                for name in book.namelist():
                    result.writestr(name, changed[name] if name in changed else book.read(name))
                for part, data in new_parts.items():
                    result.writestr(part, data)


def preflight(rows: list[PilotRow]) -> dict[str, object]:
    usable = [row for row in rows if row.excluded is None]
    return {'rows': len(rows), 'eligible': len(usable), 'excluded': dict(Counter(row.excluded for row in rows if row.excluded)),
            'manual_labels': dict(Counter(name for row in usable for name in row.labels))}
