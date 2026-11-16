"""In-memory Office exports from the same permission-checked report as Telegram."""
from datetime import date, datetime
from io import BytesIO
import math
import re

import activity_text
import display_dates as dates
import project_reports as reports
import task_control


def title(report):
    return "Отчёт по сотруднику " + reports.person_name(report, report["employee"]) if report["employee"] else "Отчёт проектного офиса"


def people(row):
    return ", ".join(p["name"] for p in row["assignees"]) or "Не назначен"


def local_date(value):
    if not value:
        return "Не указан"
    from nextcloud_objects import parse_human_datetime
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
            return date.fromisoformat(value)
        return parse_human_datetime(str(value), timezone_name=dates.zone().key).astimezone(dates.zone()).replace(tzinfo=None)
    except (ValueError, TypeError):
        return "Дата не распознана"


def filename(report, extension):
    return f'Отчёт_{"сотрудника" if report["employee"] else "проектного_офиса"}_{report["first"]}_{report["last"]}.{extension}'


def xlsx(report):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.table import Table, TableStyleInfo
    from openpyxl.utils import get_column_letter

    book = Workbook()
    book.remove(book.active)
    navy = "193B58"

    def table(name, headers, rows, widths):
        sheet = book.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        for values in [headers, *rows]:
            sheet.append(values)
        for row in sheet:
            for cell in row:
                # Untrusted names/results/subjects are literal strings, including
                # values starting with '='. No formula or external-link injection.
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.font = Font(name="Calibri", size=11, color="172B3A")
                cell.alignment = Alignment(vertical="top", horizontal="left", indent=1, wrap_text=True)
                if headers[cell.column-1] == "Источник" and isinstance(cell.value, str) and cell.value.startswith(("https://", "http://")):
                    cell.hyperlink = cell.value
                    cell.font = Font(name="Calibri", size=11, color="193B58", underline="single")
                if isinstance(cell.value, datetime):
                    cell.number_format = "dd.mm.yyyy hh:mm"
                elif isinstance(cell.value, date):
                    cell.number_format = "dd.mm.yyyy"
        for cell in sheet[1]:
            cell.fill = PatternFill("solid", fgColor=navy)
            cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        sheet.row_dimensions[1].height = 32
        for index, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        for row in sheet.iter_rows(min_row=2):
            lines = max(sum(max(1, (len(line)+max(1, widths[i]-2)-1)//max(1, widths[i]-2))
                            for line in str(cell.value or "").split("\n")) for i, cell in enumerate(row))
            sheet.row_dimensions[row[0].row].height = min(409, max(30, lines*16+8))
        if rows:
            native = Table(displayName=f"ReportTable{len(book.worksheets)}", ref=sheet.dimensions)
            native.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            sheet.add_table(native)
        sheet.freeze_panes = "A2"
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        wide = sum(widths) > 170
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3 if wide else sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = math.ceil(sum(widths)/250) if wide else 1
        sheet.page_setup.fitToHeight = 0
        sheet.print_title_rows = "1:1"
        sheet.oddFooter.center.text = "Страница &P из &N"
        return sheet

    summary = [
        ["Документ", title(report)],
        ["Период", dates.day(report["first"])+" — "+dates.day(report["last"])],
        ["Сформирован", dates.moment(report["as_of"])],
        ["Часовой пояс дат и времени", dates.zone().key],
        ["Направление", report.get("direction") or "Все доступные направления"],
        ["Проектов", len(report["boards"])],
        ["Завершено за период", len(report["results"])],
        ["Остаётся в работе", len(report["open"])],
        ["Без исполнителя", len(report["unassigned"])],
        ["Действий в журнале за период", len(report["events"])],
        ["Начало наблюдений", dates.moment(report["history_since"]) if report["history_since"] else "Нет успешного чтения"],
    ]
    table("Сводка", ["Показатель", "Значение"], summary, [38, 90])
    tasks = []
    for key, label in (("results", "Завершено за период"), ("open", "В работе сейчас")):
        for row in report[key]:
            meta, card = row["meta"] or {}, row["card"]
            ended = reports.completed_at(row)
            tasks.append([label, report["directions"].get(int(row["board"]["id"]), "Без направления"),
                          str(row["board"].get("title") or row["board"]["id"]), str(card.get("title") or "Без названия"),
                          task_control.LABELS[row["state"]], people(row),
                          ", ".join(p["name"] for p in meta.get("controllers", [])) or "Не назначены",
                          local_date(card.get("duedate")),
                          datetime.fromtimestamp(ended, dates.zone()).replace(tzinfo=None) if ended is not None else "Не подтверждено",
                          meta.get("result") or "Не указан", row["url"]])
    task_sheet = table("Задачи", ["Раздел", "Направление", "Проект", "Задача", "Статус", "Исполнители", "Контролирующие",
                    "Срок", "Завершение", "Заявленный результат", "Источник"], tasks, [24, 24, 28, 55, 25, 28, 28, 23, 23, 65, 50])
    task_sheet.print_title_cols = "D:D"
    events = [[datetime.fromtimestamp(e["occurred_at"], dates.zone()).replace(tzinfo=None),
               reports.person_name(report, e["actor_uid"], "Автор не указан"),
               activity_text.display(e), e["resource"]["title"], e["resource"]["url"]] for e in report["events"]]
    table("История", ["Дата и время", "Автор", "Действие", "Объект", "Источник"], events, [23, 24, 100, 45, 50])
    if report["employee"]:
        observations = [[e["room_title"], e["board_title"], dates.moment(e["call_start"]),
                         dates.moment(e["first_seen"]), dates.moment(e["last_seen"]), e["samples"], e["url"]]
                        for e in report["attendance"]]
        table("Участие во встречах", ["Встреча", "Проект", "Начало звонка", "Первое наблюдение", "Последнее наблюдение",
                                     "Наблюдений", "Источник"], observations, [40, 30, 28, 28, 28, 16, 50])
    notes = [[note] for note in report["warnings"]]
    if report["employee"]:
        notes += [[report["attendance_status"]], ["Наблюдения не устанавливают непрерывность и длительность участия."]]
    table("Ограничения данных", ["Что учитывать при чтении отчёта"], notes, [125])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def docx(report):
    from docx import Document
    from docx.shared import Cm, Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(2)
    section.left_margin = section.right_margin = Cm(2)
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Arial", Pt(11)
    normal.paragraph_format.space_after = Pt(6)
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3"):
        doc.styles[name].font.name = "Arial"
        doc.styles[name].font.color.rgb = RGBColor.from_string("000000")
    doc.styles["Title"].font.size = Pt(23)
    for border in doc.styles["Title"].element.xpath(".//w:pBdr"):
        border.getparent().remove(border)
    doc.add_paragraph(title(report), "Title")
    doc.add_paragraph(f'Период {dates.day(report["first"])} — {dates.day(report["last"])}\n'
                      f'Сформирован {dates.moment(report["as_of"])}')
    doc.add_paragraph("Отчёт содержит подтверждённые завершения за выбранный период, текущее состояние задач и доступную историю действий.")
    counts = doc.add_table(rows=2, cols=3)
    counts.style = "Table Grid"
    for index, (label, key) in enumerate(zip(["Завершено за период", "В работе сейчас", "Без исполнителя"], ["results", "open", "unassigned"])):
        counts.cell(0, index).text = label
        counts.cell(1, index).text = str(len(report[key]))
    for index, row in enumerate(counts.rows):
        for cell in row.cells:
            props = cell._tc.get_or_add_tcPr()
            borders = OxmlElement("w:tcBorders")
            for edge in ("top", "left", "bottom", "right"):
                border = OxmlElement("w:"+edge)
                for key, value in (("val", "single"), ("sz", "4"), ("color", "D9D9D9")):
                    border.set(qn("w:"+key), value)
                borders.append(border)
            props.append(borders)
            if index == 0:
                shade = OxmlElement("w:shd")
                shade.set(qn("w:fill"), "EAF1F6")
                props.append(shade)
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_before = Pt(4)
                paragraph.paragraph_format.space_after = Pt(4)
                for run in paragraph.runs:
                    run.font.bold = index == 0
                    run.font.color.rgb = RGBColor(0, 0, 0)

    def link(paragraph, url):
        # All URLs originate from checked native resources; never turn arbitrary
        # text into links or interpret Office fields from user content.
        relation = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
        node = OxmlElement("w:hyperlink")
        node.set(qn("r:id"), relation)
        run, props, style = OxmlElement("w:r"), OxmlElement("w:rPr"), OxmlElement("w:rStyle")
        style.set(qn("w:val"), "Hyperlink")
        props.append(style)
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "193B58")
        props.append(color)
        underline = OxmlElement("w:u")
        underline.set(qn("w:val"), "single")
        props.append(underline)
        run.append(props)
        text = OxmlElement("w:t")
        text.text = "Открыть источник"
        run.append(text)
        node.append(run)
        paragraph._p.append(node)

    for board in sorted(report["boards"], key=lambda b: (report["directions"].get(int(b["id"]), "Без направления"), str(b.get("title") or b["id"]))):
        bid = int(board["id"])
        doc.add_heading(str(board.get("title") or bid), 1)
        doc.add_paragraph("Направление: "+report["directions"].get(bid, "Без направления"))
        for key, label in (("results", "Завершено за период"), ("open", "В работе на момент запроса")):
            rows = [r for r in report[key] if int(r["board"]["id"]) == bid]
            doc.add_heading(f'{label}  {len(rows)}', 2)
            if not rows:
                doc.add_paragraph("Нет задач в этом разделе.")
            for row in rows:
                meta, card = row["meta"] or {}, row["card"]
                doc.add_heading(str(card.get("title") or "Без названия"), 3)
                doc.add_paragraph(f'{task_control.LABELS[row["state"]]}\nИсполнители: {people(row)}\n'
                                  f'Контролирующие: {", ".join(p["name"] for p in meta.get("controllers", [])) or "Не назначены"}\n'
                                  f'Срок: {dates.due(card.get("duedate"))}\n'
                                  f'Заявленный результат: {meta.get("result") or "Не указан"}')
                ended = reports.completed_at(row)
                if ended is not None:
                    doc.add_paragraph("Завершено: "+dates.moment(ended))
                link(doc.add_paragraph(), row["url"])
    doc.add_heading("История действий за период", 1)
    if not report["events"]:
        doc.add_paragraph("В доступной части журнала событий нет.")
    for event in report["events"]:
        doc.add_paragraph(dates.moment(event["occurred_at"])+" · "+
                          reports.person_name(report, event["actor_uid"], "Автор не указан"), "Heading 3")
        doc.add_paragraph(activity_text.display(event))
        link(doc.add_paragraph(), event["resource"]["url"])
    if report["employee"]:
        doc.add_heading("Подтверждённое участие во встречах", 1)
        doc.add_paragraph(report["attendance_status"])
        for entry in report["attendance"]:
            doc.add_heading(entry["room_title"], 2)
            doc.add_paragraph(f'Проект: {entry["board_title"]}\nНачало звонка: {dates.moment(entry["call_start"])}\n'
                              f'Первое наблюдение: {dates.moment(entry["first_seen"])}\nПоследнее наблюдение: {dates.moment(entry["last_seen"])}\n'
                              f'Подтверждённых наблюдений: {entry["samples"]}. Непрерывность и длительность участия не установлены.')
            link(doc.add_paragraph(), entry["url"])
    doc.add_heading("Ограничения данных", 1)
    for note in report["warnings"]:
        doc.add_paragraph(note)
    if report["history_since"]:
        doc.add_paragraph("Начало наблюдений: "+dates.moment(report["history_since"]))
    footer = section.footer.paragraphs[0]
    footer.alignment = 2
    footer.add_run("Страница ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def generate(report, extension):
    if extension not in {"xlsx", "docx"}:
        raise ValueError("Выберите Excel или Word.")
    return (xlsx if extension == "xlsx" else docx)(report)
