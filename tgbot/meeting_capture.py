"""Provider routing for website links; Telemost behavior is unchanged."""
from urllib.parse import urlsplit


async def auto_start(user, url, **kwargs):
    if urlsplit(url).hostname == 'telemost.yandex.ru':
        import telemost_jobs
        return await telemost_jobs.auto_start(user,url,**kwargs)
    from importlib.util import find_spec
    if find_spec('talk_capture_jobs') is None:
        raise ValueError('Запись Talk на этом сервере недоступна. Используйте ссылку Телемоста.')
    import talk_capture_jobs
    return await talk_capture_jobs.auto_start(user,url,**kwargs)
