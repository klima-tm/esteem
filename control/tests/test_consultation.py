import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from consultation import ConsultationStore

class ConsultationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.now=1000;self.group_mid=200
        self.brain=Mock();self.send=Mock(return_value='Message sent successfully. Message ID: 900')
        self.notify=Mock(return_value={'message_id':101,'text':'Коллеги, уточните изготовление и доставку выбранной сумки.','attachments':[102]})
        self.posted=[]
        def post(text,parent):
            self.group_mid+=1;self.posted.append((text,parent));return self.group_mid
        self.post=post;self.transcribe=Mock(return_value='Изготовление пять рабочих дней, доставка один рабочий день.')
        self.cfg={'group_id':5,'manager_ids':[7],'departments':{'production':'производственный отдел'}}
        self.path=Path(self.tmp.name)/'state.db'
        self.s=self.make()
        self.s.request({'channel':'telegram','chat':'11','source':'10','kind':'specialist','department':'production',
            'question':'Изготовление и доставка?','summary':json.dumps({'history':[],'latest':'Когда изготовите и доставите?'})})
    def make(self):
        s=ConsultationStore(self.path,self.cfg,self.notify,self.send,self.brain,self.post,self.transcribe,lambda:self.now)
        self.addCleanup(s.db.close);return s
    def event(self,mid=120,text='Пять рабочих дней.',parent=101,**kw):
        return {'id':mid,'group':5,'sender':7,'author':'Егор','stamp':self.now,'text':text,'reply_to':parent,**kw}
    def run_job(self):self.now+=3;self.s.run_once()
    def complete(self):return {'action':'answer','message':'Уточнил в производственном отделе: изготовление займёт пять рабочих дней, доставка — ориентировочно один.','evidence':[120]}
    def test_plain_reply_is_not_forwarded(self):
        self.brain.evaluate.return_value=self.complete()
        raw='Производство 5 дней. Доставка 1 день.'
        self.s.receive(self.event(text=raw));self.send.assert_not_called()
        self.run_job()
        self.assertEqual(self.send.call_args.args[2],self.complete()['message'])
        self.assertNotEqual(self.send.call_args.args[2],raw)
    def test_partial_answer_causes_team_clarification_then_customer_response(self):
        self.brain.evaluate.side_effect=[{'action':'clarify','message':'Егор, спасибо! А сколько займёт доставка в Москву?'},self.complete()]
        self.s.receive(self.event());self.run_job()
        self.send.assert_not_called();self.assertEqual(self.posted[-1][0],'Егор, спасибо! А сколько займёт доставка в Москву?')
        self.s.receive(self.event(mid=self.group_mid+1,text='Доставка один рабочий день.',parent=self.group_mid));self.run_job()
        self.assertEqual(self.send.call_count,1)
        context=self.brain.evaluate.call_args.args[0]
        self.assertEqual([m['role'] for m in context['team_history']],['agent','employee','agent','employee'])
    def test_voice_reply_is_transcribed_before_reasoning(self):
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event(text='',voice={'mime_type':'audio/ogg','size':100}))
        self.run_job()
        self.transcribe.assert_called_once_with(120,{'mime_type':'audio/ogg','size':100})
        self.assertIn('Изготовление пять',self.brain.evaluate.call_args.args[0]['team_history'][-1]['text'])
    def test_legacy_answer_is_information_not_an_exact_send(self):
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event(text='/answer — пять дней изготовления, один доставки'))
        self.run_job()
        self.assertEqual(self.send.call_args.args[2],self.complete()['message'])
    def test_reply_to_attached_photo_resolves_same_customer(self):
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event(parent=102));self.run_job()
        self.assertEqual(self.send.call_args.args[:2],('telegram','11'))
    def test_reply_to_unrelated_message_is_ignored(self):
        self.s.receive(self.event(parent=999));self.run_job()
        self.brain.evaluate.assert_not_called();self.send.assert_not_called()
    def test_unauthorized_employee_cannot_supply_text_or_voice(self):
        for changed in ({'sender':9},{'group':6}):
            with self.assertRaises(PermissionError):self.s.receive(self.event(voice={'size':10},**changed))
        self.transcribe.assert_not_called();self.send.assert_not_called()
    def test_duplicate_delivery_and_restart_do_not_send_twice(self):
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event());self.run_job()
        self.s=self.make();self.s.receive(self.event());self.run_job()
        self.assertEqual(self.send.call_count,1)
    def test_uncertain_send_is_not_retried(self):
        self.brain.evaluate.return_value=self.complete();self.send.side_effect=TimeoutError()
        self.s.receive(self.event());self.run_job();self.run_job()
        self.assertEqual(self.send.call_count,1)
        self.assertEqual(self.s.db.execute('SELECT status FROM consultation_deliveries').fetchone()[0],'uncertain')
    def test_new_customer_message_invalidates_draft(self):
        def generate(context):
            self.s.event({'channel':'telegram','chat':'11','mid':'15','text':'Нужен ещё и другой размер.','stamp':self.now})
            return self.complete()
        self.brain.evaluate.side_effect=generate
        self.s.receive(self.event());self.run_job();self.send.assert_not_called()
    def test_takeover_while_reasoning_prevents_customer_send(self):
        def generate(context):
            self.s.receive(self.event(mid=130,text='/takeover'))
            return self.complete()
        self.brain.evaluate.side_effect=generate
        self.s.receive(self.event());self.run_job();self.send.assert_not_called()
    def test_manual_takeover_records_information_without_running_model(self):
        self.s.receive(self.event(mid=119,text='/takeover'))
        self.s.receive(self.event());self.run_job()
        self.send.assert_not_called();self.brain.evaluate.assert_not_called()
        self.assertTrue(any(m['role']=='employee' for m in self.s.thread(1)))
    def test_customer_text_and_employee_replies_remain_distinct_in_context(self):
        self.s.event({'channel':'telegram','chat':'11','mid':'15','text':'Жду ответ.','stamp':self.now})
        self.s.receive(self.event())
        state=self.s.state({'channel':'telegram','chat':'11'})
        self.assertEqual(state['consultations'][0]['status'],'discussing')
        self.assertEqual(state['consultations'][0]['team_history'][-1]['author'],'Егор')
        self.assertIn('Жду ответ.',json.dumps(state['context'],ensure_ascii=False))
    def test_waiting_employee_does_not_send_customer_filler(self):
        self.brain.evaluate.return_value={'action':'wait','message':'Спасибо, жду подтверждения.'}
        self.s.receive(self.event(text='Сейчас посмотрю загрузку.'));self.run_job()
        self.send.assert_not_called();self.assertEqual(len(self.posted),1)
    def test_transcription_failure_is_reported_without_sending_customer(self):
        self.transcribe.side_effect=TimeoutError()
        self.s.receive(self.event(text='',voice={'size':10}))
        for _ in range(3):self.now+=100;self.s.run_once()
        self.send.assert_not_called();self.brain.evaluate.assert_not_called()
        self.assertEqual(len(self.posted),1)
        self.assertEqual(self.s.request_for_message(self.group_mid),1)
    def test_completed_discussion_is_retained_as_context(self):
        self.brain.evaluate.return_value=self.complete();self.s.receive(self.event());self.run_job()
        state=self.s.state({'channel':'telegram','chat':'11'})
        self.assertEqual(state['consultations'][0]['status'],'answered')
        self.assertEqual(state['consultations'][0]['team_history'][-1]['role'],'employee')
    def test_text_resend_recovers_after_failed_voice(self):
        self.transcribe.side_effect=TimeoutError()
        self.s.receive(self.event(text='',voice={'size':10}))
        for _ in range(3):self.now+=100;self.s.run_once()
        self.brain.evaluate.return_value={**self.complete(),'evidence':[self.group_mid+1]}
        self.s.receive(self.event(mid=self.group_mid+1,text='Изготовление 5 рабочих дней, доставка 1 день.',parent=self.group_mid))
        self.run_job()
        self.assertEqual(self.send.call_count,1)
    def test_reset_cancels_pending_internal_response_without_erasing_group(self):
        self.s.receive(self.event());self.now+=1
        self.s.reset({'channel':'telegram','chat':'11'});self.run_job()
        self.send.assert_not_called()
        self.assertEqual(self.s.state({'channel':'telegram','chat':'11'})['consultations'],[])
        self.assertTrue(self.s.thread(1))
    def test_unknown_reply_parent_is_resolved_only_through_actual_reply_chain(self):
        self.s.parent_lookup=Mock(return_value=101)
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event(parent=999));self.run_job()
        self.assertEqual(self.s.request_for_message(999),1)
        self.assertEqual(self.send.call_count,1)
    def test_unrelated_customer_is_not_affected(self):
        self.notify.return_value={'message_id':301,'text':'Другой клиент, другой вопрос.','attachments':[]}
        self.s.request({'channel':'telegram','chat':'22','source':'50','kind':'specialist','question':'Other question'})
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event(parent=301));self.run_job()
        self.assertEqual(self.send.call_args.args[:2],('telegram','22'))
        self.assertEqual(self.s.db.execute('SELECT status FROM requests WHERE id=1').fetchone()[0],'notified')
    def test_courtesy_after_completion_does_not_send_again(self):
        self.brain.evaluate.side_effect=[self.complete(),{'action':'silent','message':''}]
        self.s.receive(self.event());self.run_job()
        self.s.receive(self.event(mid=130,text='Пожалуйста.'));self.run_job()
        self.assertEqual(self.send.call_count,1)
        self.assertEqual(self.s.db.execute('SELECT status FROM requests WHERE id=1').fetchone()[0],'answered')
    def test_uncertain_customer_send_cannot_be_retried_via_a_new_staff_message(self):
        self.brain.evaluate.return_value=self.complete();self.send.side_effect=TimeoutError()
        self.s.receive(self.event());self.run_job()
        self.s.receive(self.event(mid=130,text='Да, подтверждаю те же сроки.'));self.run_job()
        self.assertEqual(self.send.call_count,1)

    def test_reset_restores_ai_from_waiting_human_and_explicit_takeover(self):
        self.s.reset({'channel':'telegram','chat':'11'})
        for takeover in (False,True):
            with self.subTest(takeover=takeover):
                self.now+=10
                self.notify.return_value={'message_id':301+int(takeover),'text':'Human requested','attachments':[]}
                r=self.s.request({'channel':'telegram','chat':'11','source':str(self.now),'kind':'human','question':'Connect a manager'})
                parent=301+int(takeover)
                if takeover:self.s.receive(self.event(mid=400,text='/takeover',parent=parent))
                self.s.receive(self.event(mid=410+int(takeover),parent=parent))
                self.assertFalse(self.s.state({'channel':'telegram','chat':'11'})['allowed'])
                self.now+=1
                self.s.reset({'channel':'telegram','chat':'11'})
                self.run_job()
                self.send.assert_not_called()
                self.s.receive(self.event(mid=420+int(takeover),text='/takeover',parent=parent))
                self.s.receive(self.event(mid=430+int(takeover),parent=parent))
                self.run_job()
                state=self.s.state({'channel':'telegram','chat':'11','stamp':self.now})
                self.assertTrue(state['allowed'])
                self.assertEqual(state['consultations'],[])
                self.assertEqual(self.s.db.execute('SELECT status FROM requests WHERE id=?',(r['id'],)).fetchone()[0],'closed')
                self.assertIsNone(self.s.db.execute("SELECT 1 FROM team_jobs WHERE request_id=? AND status!='done'",(r['id'],)).fetchone())
                self.send.assert_not_called()
        self.s=self.make()
        self.assertTrue(self.s.state({'channel':'telegram','chat':'11'})['allowed'])

    def test_reset_does_not_resume_another_customers_handoff(self):
        self.s.request({'channel':'telegram','chat':'22','source':'2','kind':'human','question':'Manager please'})
        self.s.reset({'channel':'telegram','chat':'11'})
        self.assertFalse(self.s.state({'channel':'telegram','chat':'22'})['allowed'])

if __name__=='__main__':unittest.main()
