"""Read-only eligibility shared by dashboard and the command worker."""
def available(db,ident):
    row=db.execute("""SELECT j.phase,j.transcript_json IS NOT NULL,j.checked_status,
        length(m.raw_text)>0,length(m.checked_text)>0,m.failure_stage,j.updated_at,j.attempts
        FROM media_jobs j JOIN materials m ON m.id=j.material_id AND m.user_id=j.user_id
        WHERE m.id=? AND m.kind='meeting' AND j.state='failed' AND m.generation_state='ready'
        AND m.status='failed' AND NOT coalesce(length(m.protocol_text),0) AND NOT coalesce(length(m.draft_id),0)
        AND (length(m.recording_name)>0 OR length(j.source_recording_name)>0 OR j.file_id LIKE 'miniapp:%'
             OR j.file_id IN ('talk-recording','zoom-rtms','telemost-recording'))""",(ident,)).fetchone()
    if not row:return None
    phase,checkpoint,checked,raw,copy,error,updated,attempts=row
    if error in ('no_speech','invalid_media','size','duration','access','identity'):return None
    if raw and not checkpoint:return None
    if phase=='finalizing':key='saving'
    elif not checkpoint:key='recognition'
    elif phase=='saving' and checked=='passed' and copy:key='saving'
    else:key='checking'
    return {'stage':key,'version':f'{updated}-{attempts}-{phase}'}

def resume(item,value):
    import media_jobs,workflow_store
    with workflow_store._connect() as db:expected=available(db,item['id'])
    if not expected or value.get('retry')!=expected:
        raise ValueError('Состояние обработки изменилось. Обновите карточку.')
    if not media_jobs.retry(item['id'],item['user_id'],cabinet=True):
        raise ValueError('Не удалось продолжить. Проверьте запись и очередь.')
    return {'message':'Обработка поставлена в очередь.'}
