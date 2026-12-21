"""Safe, actionable web errors without credential-bearing exception text."""
import asyncio
import aiohttp
import nextcloud_objects as nc

class SummaryPreparationError(RuntimeError):
    def __init__(self,cause):
        self.cause=cause
        super().__init__('Summary preparation failed')

def summary_failure(error):
    if isinstance(error,nc.NextcloudError):return 'Не удалось прочитать настройки шаблона в Nextcloud. Проверьте доступность Nextcloud и шаблона.'
    if isinstance(error,aiohttp.ClientHttpProxyError):
        return ('Прокси отклонил авторизацию. Администратору нужно проверить учётные данные прокси.' if error.status==407 else 'Прокси не установил соединение с сервисом суммаризации. Обратитесь к администратору.')
    if isinstance(error,(asyncio.TimeoutError,aiohttp.ServerTimeoutError)):
        return 'Сервис суммаризации не ответил вовремя. Повторите после восстановления сервиса.'
    if isinstance(error,aiohttp.ClientConnectorDNSError):return 'Не удалось определить адрес сервиса суммаризации или прокси. Администратору нужно проверить DNS.'
    if isinstance(error,aiohttp.ClientConnectionError):return 'Нет соединения с сервисом суммаризации. Повторите после восстановления соединения.'
    if type(error).__name__=='InvalidOpenAIKey':return 'Сервис суммаризации отклонил API-ключ. Обратитесь к администратору.'
    if type(error).__name__=='UnsupportedOpenAIRegion':return 'Сервис суммаризации отклонил подключение из текущего региона. Обратитесь к администратору.'
    if isinstance(error,ValueError):return 'Не удалось подготовить результат суммаризации. Администратору нужно проверить ответ сервиса и шаблон.'
    return 'Не удалось подготовить новый протокол. Обратитесь к администратору.'

def message(action,error):
    if isinstance(error,SummaryPreparationError):
        return summary_failure(error.cause)+' Предыдущий протокол сохранён. После устранения причины можно повторить суммаризацию.'


    read=action in {'book_rules_read','book_rules_test','book_manage_pending','book_manage_preview','folders','projects','book_tree','book_catalog','editor','people','templates','template_read','settings_read'}
    service='BookStack' if action.startswith('book_') else 'Nextcloud'
    prefix={'folders':'Не удалось обновить папки. ','create_project':'Не удалось подтвердить создание папки. ',
            'delete_folder':'Не удалось подтвердить удаление папки. ','book_tree':'Не удалось загрузить дерево BookStack. '}.get(action,'')
    uncertain='' if read else ' Перед повтором проверьте результат: операция могла выполниться.'
    if isinstance(error,aiohttp.ClientConnectorDNSError):
        return prefix+'Сервер не смог определить адрес '+service+' (ошибка DNS). Попробуйте обновить позже.'+uncertain
    if isinstance(error,(asyncio.TimeoutError,aiohttp.ServerTimeoutError)):
        return prefix+service+' не ответил вовремя. Попробуйте позже.'+uncertain
    if isinstance(error,aiohttp.ClientConnectionError):
        return prefix+'Нет соединения с '+service+'. Попробуйте позже.'+uncertain
    if isinstance(error,nc.NextcloudError):
        hints={401:'Требуется повторное подключение служебной учётной записи.',403:'У служебной учётной записи нет доступа.',404:'Папка или файл не найдены.',429:'Nextcloud временно ограничил запросы.'}
        return prefix+hints.get(error.status,'Nextcloud не подтвердил операцию.')+uncertain
    if isinstance(error,ValueError):return str(error)
    return prefix+'Возникла внутренняя ошибка. Обратитесь к администратору.'+uncertain
