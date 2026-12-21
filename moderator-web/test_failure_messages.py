import unittest
from presentation import describe, diarization_warning


class FailureMessagesTests(unittest.TestCase):
    def test_specific_reasons_reach_the_card(self):
        for code, phrase in [('memory','нехватки памяти'),('moderation_format','неподдерживаемом формате'),
                             ('moderation_timeout','тайм-ауту'),('moderation_incomplete','Подробная причина')]:
            item=dict(status='failed',generation_state='ready',has_protocol=False,has_checked=True,
                      failure_stage=code)
            result=describe(item, {}, {}, {})
            self.assertIn(phrase,result['error_detail'])
            self.assertNotIn('проверьте звук',result['error_detail'])

    def test_abnormal_speaker_count_is_not_treated_as_attendee_count(self):
        text='\n'.join(f'- **00:00:01–00:00:02** Спикер {n}: example' for n in range(1,142))
        self.assertIn('141',diarization_warning(text))
        self.assertIn('не подтверждённое число участников',diarization_warning(text))
        self.assertEqual(diarization_warning('- **00:00:01–00:00:02** Спикер 219: example'),'')
