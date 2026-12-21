"""Meeting destinations in the owner's Telegram chat, independent of its source."""
from aiogram.types import InlineKeyboardButton
import logging

import bookstack_publish as bookstack
import folder_wiki
import rich_ui
import bookstack_access


def buttons(item):
    return ([InlineKeyboardButton(text="Выгрузить в BookStack", callback_data=f"m:bookstack:{item['id']}")]
            if bookstack_access.menu_allowed(item.get('user_id'),item) else [])


async def handle(query, item, parts):
    import material_ui as ui

    back = [ui.button("К встрече", f"m:open:{item['id']}")]
    if query.message.chat.type != "private" or query.message.chat.id != query.from_user.id:
        await query.message.answer("Откройте встречу в личном чате с ботом.")
        return
    if item.get("status") != "passed" or item.get("generation_state") != "done" or not item.get("protocol_text") or not item.get("cloud_saved"):
        await ui.present(query, "Дождитесь готовности суммаризации и сохранения материалов.", ui.markup([back]))
        return
    try:
        if parts[1] == "wiki":
            await ui.present(query, "Откройте файлы встречи в Nextcloud.", ui.markup([back]))
            return
        await bookstack_access.require_admin(material_id=item['id'])
        config = await bookstack.prepare_destination(item["id"], item)
        protocol = await folder_wiki.reviewed_text(item)
        title, body = bookstack.content_for(item, protocol)
        digest = bookstack.digest_for(title, body, config)
        confirmed = parts[3] if len(parts) == 4 else None
        if confirmed == digest:
            link = await bookstack.publish(item["id"], title, body, config, digest)
            await ui.present(query, "Итоги сохранены в BookStack\nКнига: ТранскрибаторБот\nПроект: " + config["project_name"],
                ui.markup([[InlineKeyboardButton(text="Открыть в BookStack", url=link)], back]))
            return
        warning = "Итоги или место публикации изменились. Проверьте свежий предпросмотр.\n\n" if confirmed else ""
        excerpt = body if len(body) <= 2400 else body[:2400] + "\n\nПоказано начало. Полный текст доступен в материалах встречи."
        subtitle = f"Книга: {bookstack.BOOK}\nГлава: {config['project_name']}\n{title}"
        text = "Выгрузка в BookStack\n" + subtitle + "\n\n" + warning + excerpt
        rows = [[ui.button("Подтвердить выгрузку", f"m:bookstack:{item['id']}:{digest}")],
                [ui.button("Читать полный протокол", f"m:view:{item['id']}:protocol:0")], back]
        await ui.present(query, text, ui.markup(rows),
                         html=rich_ui.reading("Выгрузка в BookStack", subtitle, warning + excerpt, links=True))
    except ValueError as error:
        await ui.present(query, str(error), ui.markup([back]))
    except Exception as error:
        logging.warning("Telegram meeting publication deferred (%s)", type(error).__name__)
        await ui.present(query, "Не удалось подтвердить действие. Проверьте материалы и попробуйте открыть встречу позже.",
                         ui.markup([back]))
