import copy,unittest
import weekly_status as w

SOURCE='''# Текст
- **00:00:01–00:00:05** Вадим, тебе слово.
- **00:00:06–00:00:10** Макеты отправлены. На неделе планирую согласовать.
- **00:00:11–00:00:15** Вадим, подготовь схемы всех пяти блоков.
- **00:00:16–00:00:19** Да, я понял. Хорошо.
'''
def report():
 return {'report_period':None,'plan_period':'Текущая неделя','directions':[{'name':'Аналитика','owner':'Вадим',
 'owner_refs':['S0001'],'done':[{'text':'Макеты отправлены','source_refs':['S0002']}],
 'current':[],'plans':[{'text':'Согласовать макеты','source_refs':['S0002']}],'blockers':[]}],
 'questions':[],'decisions':[],'tasks':[{'title':'Подготовить схемы','description':'Для пяти блоков',
 'assignee':'Вадим','due_date':None,'source_refs':['S0003','S0004'],
 'kind':'explicit_assignment','assignment_refs':['S0003'],'acceptance_refs':['S0004']}],'notes':[]}
class Weekly(unittest.TestCase):
 def setUp(self):self.refs,self.data=w.sources(SOURCE)
 def test_plans_stay_out_of_tasks_and_both_render(self):
  draft=w.adapt(report(),self.refs);text=w.render(draft)
  self.assertEqual(len(draft['tasks']),1);self.assertEqual(draft['tasks'][0]['due_date'],None)
  self.assertIn('**Следующие действия**',text);self.assertIn('Согласовать макеты',text)
  self.assertIn('## Новые поручения',text);self.assertIn('00:00:11–00:00:15',text)
  self.assertEqual(draft['calendar_events'],[])
 def test_unknown_reference_rejected(self):
  r=report();r['tasks'][0]['source_refs']=['S9999']
  with self.assertRaises(ValueError):w.adapt(r,self.refs)
 def test_quote_is_copied_from_source_not_generated(self):
  r=report();r['tasks'][0]['quote']='Сделать до пятницы'
  draft=w.adapt(r,self.refs)
  self.assertEqual(draft['tasks'][0]['evidence_quote'],self.refs['S0003']['text'])
  self.assertNotIn('Сделать до пятницы',draft['tasks'][0]['evidence_quote'])
 def test_named_owner_needs_source(self):
  r=report();r['directions'][0]['owner_refs']=[]
  with self.assertRaises(ValueError):w.adapt(r,self.refs)
  r['directions'][0]['owner']=None
  self.assertIn('Не определён',w.render(w.adapt(r,self.refs)))
 def test_invalid_calendar_date_rejected(self):
  r=report();r['tasks'][0]['due_date']='2026-02-31'
  with self.assertRaises(ValueError):w.adapt(r,self.refs)
 def test_direct_assignment_does_not_require_acceptance_keyword(self):
  r=report();r['tasks'][0]['acceptance_refs']=[]
  self.assertEqual(len(w.adapt(r,self.refs)['tasks']),1)
 def test_agreement_requires_acceptance_evidence(self):
  r=report();r['tasks'][0]['kind']='accepted_agreement';r['tasks'][0]['acceptance_refs']=[]
  with self.assertRaises(ValueError):w.adapt(r,self.refs)
 def test_compact_evidence_and_duplicate_removal(self):
  r=report();r['directions'][0]['current']=copy.deepcopy(r['directions'][0]['plans'])
  text=w.render(w.adapt(r,self.refs))
  self.assertEqual(text.count('Согласовать макеты'),1)
  body,appendix=text.split('## Основания по расшифровке')
  self.assertNotIn('00:00:',body);self.assertIn('00:00:',appendix)
 def test_name_absent_in_context_is_not_guessed(self):
  r=report();r['directions'][0]['owner']='Пётр'
  draft=w.adapt(r,self.refs);self.assertIsNone(draft['weekly_status']['report']['directions'][0]['owner'])
 def test_familiar_name_does_not_remove_confirmed_owner(self):
  refs={'S0001':{'text':'Паш, тебе слово.','timecode':'00:00:01–00:00:05'}}
  self.assertEqual(w.grounded_name('Павел Максименко',['S0001'],refs,['Павел Максименко']),'Павел Максименко')
 def test_several_dmitrys_not_disambiguated_from_first_name(self):
  refs={'S0001':{'text':'Дима, тебе слово.','timecode':'00:00:01–00:00:05'}}
  self.assertEqual(w.grounded_name('Дмитрий Аксёнов',['S0001'],refs,['Дмитрий Аксёнов','Дмитрий Платонов']),'Дима (фамилия не установлена)')
 def test_interrupted_handoff_does_not_assign_previous_speaker(self):
  refs=copy.deepcopy(self.refs);refs['S0001']['text']='Никита Фомин, тебе слово.'
  refs['S0002']['text']='А Дима, у нас сейчас Дима. Меня забыли. Отчёт по карточкам.'
  r=report();r['directions'][0]['owner']='Никита Фомин'
  draft=w.adapt(r,refs)
  self.assertIsNone(draft['weekly_status']['report']['directions'][0]['owner'])
 def test_missing_timecodes_rejected(self):
  with self.assertRaises(ValueError):w.sources('Просто текст')
 def test_schema_source_enum_not_duplicated(self):
  import json
  schema=w.schema(self.refs)
  self.assertEqual(schema['$defs']['source']['enum'],list(self.refs))
 def test_adapter_does_not_change_input(self):
  value=report();before=copy.deepcopy(value);draft=w.adapt(value,self.refs)
  draft['weekly_status']['report']['directions'][0]['name']='Changed'
  self.assertEqual(value,before)
if __name__=='__main__':unittest.main()
