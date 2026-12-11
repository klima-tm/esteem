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
    def complete(self,*answers,**kw):return {'action':'answer','message':'Уточнил в производственном отделе: изготовление займёт пять рабочих дней, доставка — ориентировочно один.','evidence':[120],'answers':list(answers or (0,)),**kw}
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

    # Later questions while a discussion is open
    def ask(self,source='20',kind='specialist',question='Можно в рассрочку?',mid=150,**kw):
        self.notify.side_effect=None
        self.notify.return_value={'message_id':mid,'text':question,'attachments':[]}
        return self.s.request({'channel':'telegram','chat':'11','source':source,'kind':kind,'question':question,**kw})
    def status(self):return self.s.db.execute('SELECT status FROM requests WHERE id=1').fetchone()[0]
    def mode(self):return self.s.state({'channel':'telegram','chat':'11'})['mode']
    def answered(self):return {q['id']:q['answered'] for q in self.s.context(1)['questions']}

    def test_second_question_is_posted_in_the_same_thread(self):
        r=self.ask()
        self.assertEqual((r['id'],r['notified']),(1,True))
        self.assertEqual(self.notify.call_count,2)
        self.assertEqual(self.notify.call_args.args[3],'Можно в рассрочку?')
        self.assertEqual(self.notify.call_args.kwargs['followup'],{'kind':'specialist','reply_to':101,'restate_original':False})
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM requests').fetchone()[0],1)
        self.assertEqual(self.s.request_for_message(150),1)
        q=self.s.state({'channel':'telegram','chat':'11'})['consultations'][0]['questions']
        self.assertEqual([(x['question'],x['posted_to_team'],x['pending']) for x in q],
            [('Изготовление и доставка?',True,True),('Можно в рассрочку?',True,True)])
    def test_same_message_never_posts_twice_even_after_restart(self):
        self.ask();self.ask(question='Другая формулировка')
        self.s=self.make();self.ask()
        self.assertEqual(self.notify.call_count,2)
    def test_staff_can_reply_to_either_post(self):
        self.ask();self.brain.evaluate.return_value={'action':'wait','message':'Жду.'}
        for mid,parent in ((160,101),(161,150)):
            self.s.receive(self.event(mid=mid,parent=parent))
        self.assertEqual([m['message_id'] for m in self.s.thread(1) if m['role']=='employee'],[160,161])
    def test_failed_second_post_is_not_reported_as_notified_or_retried(self):
        self.notify.side_effect=TimeoutError()
        p={'channel':'telegram','chat':'11','source':'20','kind':'human','question':'Менеджера'}
        with self.assertLogs('esteem.handoff','ERROR'):self.assertFalse(self.s.request(p)['notified'])
        self.assertFalse(self.s.request(p)['notified'])
        self.assertEqual(self.notify.call_count,2);self.assertEqual(self.mode(),'waiting')
        self.assertFalse(self.s.context(1)['questions'][1]['posted_to_team'])
        self.assertTrue(self.ask(source='21')['notified'])
    def test_interrupted_second_post_is_uncertain_after_restart(self):
        def stop(*a,**k):raise KeyboardInterrupt
        self.notify.side_effect=stop
        with self.assertRaises(KeyboardInterrupt):self.s.request({'channel':'telegram','chat':'11','source':'20','kind':'specialist','question':'Q'})
        self.s=self.make()
        self.assertEqual(self.s.db.execute('SELECT status FROM request_followups').fetchone()[0],'uncertain')
        self.assertFalse(self.ask()['notified']);self.assertEqual(self.notify.call_count,2)
    def test_human_request_in_open_discussion_pauses_ai_but_allows_its_acknowledgement(self):
        self.s.receive(self.event())
        self.assertTrue(self.ask(source='20',kind='human',question='Позовите менеджера')['notified'])
        self.assertEqual(self.mode(),'waiting_human')
        self.assertTrue(self.s.begin_send({'channel':'telegram','chat':'11','source':'20'})['allowed'])
        self.assertFalse(self.s.begin_send({'channel':'telegram','chat':'11','source':'21'})['allowed'])
        self.ask(source='22',mid=151);self.assertEqual(self.mode(),'waiting_human')
    def test_second_question_never_releases_manual_takeover(self):
        self.s.receive(self.event(mid=119,text='/takeover'))
        self.ask(kind='human');self.assertEqual((self.status(),self.mode()),('taken','human'))
    def test_second_question_invalidates_an_answer_being_drafted(self):
        def generate(context):self.ask();return self.complete()
        self.brain.evaluate.side_effect=generate
        self.s.receive(self.event());self.run_job();self.send.assert_not_called()
        self.assertEqual(self.answered(),{0:False,1:False})
    def test_answer_in_flight_keeps_newer_human_request_pending(self):
        def sending(*a):self.ask(kind='human',question='Менеджера');return 'Message sent successfully. Message ID: 900'
        self.send.side_effect=sending
        self.brain.evaluate.side_effect=[self.complete(),{'action':'silent','message':''}]
        self.s.receive(self.event());self.run_job()
        self.assertEqual((self.status(),self.mode()),('discussing','waiting_human'))
        self.run_job()
        self.assertEqual((self.status(),self.mode()),('discussing','waiting_human'))
    def test_complete_answer_covers_second_question_and_next_one_opens_new_request(self):
        self.ask();self.brain.evaluate.return_value=self.complete(0,1)
        self.s.receive(self.event());self.run_job()
        self.assertEqual((self.status(),self.mode()),('answered','active'))
        self.assertEqual(self.answered(),{0:True,1:True})
        self.assertEqual(self.ask(source='30',mid=170)['id'],2)
        self.assertNotIn('followup',self.notify.call_args.kwargs)
    def test_each_question_is_answered_as_soon_as_staff_resolve_it(self):
        for first,second in ((0,1),(1,0)):
            with self.subTest(first=first):
                self.setUp();self.ask()
                self.brain.evaluate.side_effect=[self.complete(first,message='A'),self.complete(second,message='B')]
                self.s.receive(self.event());self.run_job()
                self.assertEqual([c.args[2] for c in self.send.call_args_list],['A'])
                self.assertEqual((self.status(),self.mode(),self.posted),('discussing','waiting',[]))
                self.assertEqual(self.answered(),{first:True,second:False})
                self.run_job();self.assertEqual(self.send.call_count,1)
                self.s=self.make();self.assertEqual(self.answered(),{first:True,second:False})
                self.s.receive(self.event(mid=160,parent=150));self.run_job()
                self.assertEqual([c.args[2] for c in self.send.call_args_list],['A','B'])
                self.assertEqual((self.status(),self.mode()),('answered','active'))
    def test_part_of_one_question_is_sent_at_once_and_the_rest_later(self):
        self.brain.evaluate.side_effect=[{**self.complete(message='A'),'answers':[],'team_message':'А доставка?'},
            {'action':'silent','message':''},self.complete(0,message='B')]
        self.s.receive(self.event());self.run_job()
        self.assertEqual(([c.args[2] for c in self.send.call_args_list],self.posted),(['A'],[('А доставка?',120)]))
        self.assertEqual((self.status(),self.mode(),self.answered()),('discussing','waiting',{0:False}))
        self.assertTrue(self.s.state({'channel':'telegram','chat':'11'})['consultations'][0]['questions'][0]['pending'])
        self.s.receive(self.event(mid=250,text='Ок'));self.run_job()
        self.assertEqual((self.send.call_count,self.status()),(1,'discussing'))
        self.s.receive(self.event(mid=260,text='Один день.',parent=self.group_mid));self.run_job()
        self.assertEqual([c.args[2] for c in self.send.call_args_list],['A','B'])
        self.assertEqual([d['text'] for d in self.s.context(1)['previous_deliveries']],['A','B'])
        self.assertEqual((self.status(),self.mode(),self.answered()),('answered','active',{0:True}))
    def test_price_answer_goes_out_while_human_request_keeps_ai_paused(self):
        self.ask(kind='human',question='Менеджера')
        self.brain.evaluate.side_effect=[self.complete(0),self.complete(1)]
        self.s.receive(self.event());self.run_job()
        self.assertEqual(self.send.call_count,1)
        self.assertEqual((self.status(),self.mode()),('discussing','waiting_human'))
        self.s.receive(self.event(mid=160,parent=150));self.run_job()
        self.assertEqual((self.send.call_count,self.status(),self.mode()),(2,'answered','active'))
    def test_answering_human_request_first_leaves_other_question_pending(self):
        self.ask(kind='human',question='Менеджера');self.brain.evaluate.return_value=self.complete(1)
        self.s.receive(self.event());self.run_job()
        self.assertEqual((self.status(),self.mode()),('discussing','waiting'))
    def test_silent_keeps_unanswered_question_open(self):
        self.ask();self.brain.evaluate.side_effect=[self.complete(0),{'action':'silent','message':''}]
        self.s.receive(self.event());self.run_job()
        self.s.receive(self.event(mid=160,text='Пожалуйста.'));self.run_job()
        self.assertEqual((self.status(),self.mode(),self.send.call_count),('discussing','waiting',1))
        self.assertEqual(self.ask(source='21',mid=170)['id'],1)
    def test_correction_does_not_mark_the_other_question_answered(self):
        self.ask();self.brain.evaluate.side_effect=[self.complete(0),{**self.complete(),'answers':[]}]
        self.s.receive(self.event());self.run_job()
        self.s.receive(self.event(mid=160,text='Исправление: шесть дней.'));self.run_job()
        self.assertEqual((self.send.call_count,self.answered()),(2,{0:True,1:False}))
    def test_gap_in_another_question_is_asked_after_the_customer_answer(self):
        self.ask();order=[]
        self.send.side_effect=lambda *a:order.append('customer') or 'Message sent successfully. Message ID: 900'
        self.s.group_send=lambda text,parent:order.append('team') or self.post(text,parent)
        self.brain.evaluate.side_effect=[self.complete(0,team_message='А какой первый взнос?'),self.complete(1)]
        self.s.receive(self.event(mid=160));self.run_job()
        self.assertEqual((order,self.posted),(['customer','team'],[('А какой первый взнос?',160)]))
        self.s.receive(self.event(mid=260,parent=self.group_mid));self.run_job()
        self.assertEqual((order,self.status()),(['customer','team','customer'],'answered'))
    def test_outdated_gap_question_is_not_posted(self):
        def sending(*a):self.s.receive(self.event(mid=160,text='Взнос 20%.',parent=150));return 'Message sent successfully. Message ID: 900'
        self.ask();self.send.side_effect=sending
        self.brain.evaluate.return_value=self.complete(0,team_message='А какой первый взнос?')
        self.s.receive(self.event());self.run_job()
        self.assertEqual((self.posted,self.status()),([],'discussing'))
        self.assertEqual(self.s.db.execute('SELECT status FROM team_jobs').fetchone()[0],'received')
    def test_failed_gap_question_never_resends_the_customer_answer(self):
        self.ask();self.brain.evaluate.return_value=self.complete(0,team_message='А какой первый взнос?')
        self.s.group_send=Mock(side_effect=[TimeoutError(),300])
        self.s.receive(self.event())
        with self.assertLogs('esteem.handoff','ERROR'):self.run_job()
        self.run_job();self.s=self.make();self.run_job()
        self.assertEqual((self.send.call_count,self.answered()),(1,{0:True,1:False}))
        self.assertEqual(self.s.request_for_message(300),1)
    def test_unconfirmed_customer_answer_covers_nothing(self):
        self.ask();self.send.side_effect=TimeoutError();self.brain.evaluate.return_value=self.complete(0,team_message='Q')
        self.s.receive(self.event())
        with self.assertLogs('esteem.handoff','ERROR'):self.run_job()
        self.assertEqual(self.answered(),{0:False,1:False})
        self.assertNotIn('Q',[text for text,_ in self.posted])
    def test_discussion_closed_or_taken_during_send_is_not_reopened(self):
        for command,expected in (('/resume',('closed','active')),('/takeover',('taken','human')),('reset',('closed','active'))):
            with self.subTest(command=command):
                self.setUp();self.ask()
                def sending(*a):
                    if command=='reset':self.s.reset({'channel':'telegram','chat':'11'})
                    else:self.s.receive(self.event(mid=170,text=command))
                    return 'Message sent successfully. Message ID: 900'
                self.send.side_effect=sending
                self.brain.evaluate.return_value=self.complete(0,team_message='А какой первый взнос?')
                self.s.receive(self.event());self.run_job()
                self.assertEqual(((self.status(),self.mode()),self.posted),(expected,[]))
                self.run_job();self.assertEqual(self.send.call_count,1)
    def test_closed_discussion_has_nothing_pending_for_customer_ai(self):
        self.ask();self.s.receive(self.event(mid=160,text='/resume'))
        questions=self.s.state({'channel':'telegram','chat':'11'})['consultations'][0]['questions']
        self.assertEqual([q['pending'] for q in questions],[False,False])
    def test_old_answers_are_migrated_as_covering_the_original_question(self):
        self.brain.evaluate.return_value=self.complete()
        self.s.receive(self.event());self.run_job()
        with self.s.db:self.s.db.execute('ALTER TABLE consultation_deliveries DROP COLUMN covers')
        self.s=self.make();self.assertEqual(self.answered(),{0:True})
        self.s=self.make();self.assertEqual(self.answered(),{0:True})
    def test_model_answer_must_name_known_questions(self):
        from consultation_reasoner import Reasoner
        context={'team_history':[{'message_id':120,'role':'employee','text':'5'}],'questions':[{'id':0},{'id':4}],'previous_deliveries':[]}
        brain=Reasoner('/nonexistent')
        def evaluate(**kw):
            brain._call=lambda *a:{'action':'answer','message':'x','evidence':[120],**kw}
            return brain.evaluate(context)
        self.assertEqual(evaluate(answers=[4])['team_message'],'')
        self.assertEqual(evaluate(answers=[])['answers'],[])
        for bad in ({},{'answers':[9]},{'answers':['0']},{'answers':[False]},{'answers':[0],'team_message':5}):
            with self.subTest(bad=bad),self.assertRaises(ValueError):evaluate(**bad)
    def test_discussion_finished_while_posting_is_reopened_unless_reset(self):
        for finish,expected in (('resume','notified'),('reset','closed')):
            with self.subTest(finish=finish):
                self.now+=10;source=str(self.now);base=1000+self.now
                self.s.reset({'channel':'telegram','chat':'11'});self.now+=1
                rid=self.ask(source='a'+source,mid=base)['id']
                def post(*a,**k):
                    self.now+=1
                    if finish=='resume':self.s.receive(self.event(mid=base+2,text='/resume',parent=base))
                    else:self.s.reset({'channel':'telegram','chat':'11'})
                    return {'message_id':base+1,'text':'Q','attachments':[]}
                self.notify.side_effect=post
                self.s.request({'channel':'telegram','chat':'11','source':'b'+source,'kind':'human','question':'Q'})
                self.assertEqual(self.s.db.execute('SELECT status FROM requests WHERE id=?',(rid,)).fetchone()[0],expected)
                self.assertEqual(self.mode(),'waiting_human' if finish=='resume' else 'active')
    def test_unconfirmed_first_post_is_restated_and_becomes_manageable(self):
        self.notify.side_effect=TimeoutError()
        with self.assertLogs('esteem.handoff','ERROR'):
            rid=self.s.request({'channel':'telegram','chat':'33','source':'1','kind':'specialist','question':'Q1'})['id']
        self.notify.side_effect=None;self.notify.return_value={'message_id':301,'text':'Q1, Q2','attachments':[]}
        self.assertTrue(self.s.request({'channel':'telegram','chat':'33','source':'2','kind':'specialist','question':'Q2'})['notified'])
        self.assertEqual(self.notify.call_args.kwargs['followup'],{'kind':'specialist','reply_to':None,'restate_original':True})
        self.s.receive(self.event(mid=310,text='/resume',parent=301))
        self.assertEqual(self.s.db.execute('SELECT status FROM requests WHERE id=?',(rid,)).fetchone()[0],'closed')
    def test_simultaneous_messages_open_one_request(self):
        import threading
        gate=threading.Barrier(2,timeout=5);mids=iter(range(500,510))
        def post(*a,**k):gate.wait();return {'message_id':next(mids),'text':a[3],'attachments':[]}
        self.notify.side_effect=post
        threads=[threading.Thread(target=self.s.request,args=({'channel':'telegram','chat':'44','source':str(i),'kind':'specialist','question':'Q'+str(i)},)) for i in range(2)]
        for t in threads:t.start()
        for t in threads:t.join(10)
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM requests WHERE chat='44'").fetchone()[0],1)
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM request_followups WHERE chat='44' AND status='sent'").fetchone()[0],1)

if __name__=='__main__':unittest.main()
