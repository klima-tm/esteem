import unittest
from unittest.mock import Mock,patch
import test_bridge as helpers
from test_bridge import message

class HandoffAdapterTests(unittest.TestCase):
    create_worker=helpers.BridgeTests.create_worker
    feed=helpers.BridgeTests.feed
    status=helpers.BridgeTests.status
    def setUp(self):
        helpers.BridgeTests.setUp(self)
        self.config['handoff_enabled']=True
        self.handoff=Mock()
        self.handoff.state.return_value={'allowed':True,'ack_source':None}
        self.handoff.call.return_value={'allowed':True,'token':'lease'}
        patcher=patch('bridge.handoff_module',return_value=self.handoff)
        patcher.start();self.addCleanup(patcher.stop)
    def test_paused_customer_is_recorded_without_model_reply(self):
        self.handoff.state.return_value={'allowed':False,'ack_source':None}
        self.feed([message(1)])
        self.worker.tick()
        self.assertEqual(self.status(1),'cancelled')
        self.assertEqual(self.model.calls,[]);self.assertEqual(self.chip.sent,[])
        self.assertEqual(self.worker.db.execute("SELECT count(*) FROM messages WHERE role='user'").fetchone()[0],1)
    def test_takeover_during_generation_cancels_prepared_reply(self):
        def generate(*args):
            self.handoff.state.return_value={'allowed':False,'ack_source':None}
            return 'old prepared reply'
        self.model.reply=generate
        self.feed([message(1)]);self.worker.tick()
        self.assertEqual(self.status(1),'cancelled');self.assertEqual(self.chip.sent,[])
    def test_resume_answers_only_new_customer_message(self):
        self.handoff.state.return_value={'allowed':False,'ack_source':None}
        self.feed([message(1)]);self.worker.tick()
        self.handoff.state.return_value={'allowed':True,'ack_source':None}
        self.now=1010
        self.feed([message(1),message(2,stamp=1010)])
        self.worker.tick()
        self.assertEqual(self.chip.sent,[(11,2,'reply: hello')])
    def test_human_outgoing_messages_stay_in_native_history(self):
        self.handoff.state.return_value={'allowed':False,'ack_source':None}
        self.feed([message(1),message(2,'Manager confirmed dimensions',out=True)])
        self.worker.tick()
        self.assertTrue(any('Manager confirmed dimensions' in r['text'] for r in self.worker.history(11)))
    def test_final_delivery_permit_can_cancel_even_after_generation(self):
        self.handoff.call.return_value={'allowed':False}
        self.feed([message(1)]);self.worker.tick()
        self.assertEqual(self.status(1),'cancelled');self.assertEqual(self.chip.sent,[])

    def test_reset_then_message_replies_through_real_handoff_store(self):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'control'))
        from consultation import ConsultationStore
        from bridge import RESET_REPLY
        store=ConsultationStore(Path(self.temp.name)/'handoff.db',
            {'group_id':5,'manager_ids':[7]},Mock(return_value={'message_id':101,'text':'Manager requested'}),
            Mock(),Mock(),Mock(),Mock(),lambda:self.now)
        self.addCleanup(store.db.close)
        self.config['reset_allowed_chat_ids']=[11]
        self.handoff.call.side_effect=lambda route,payload: getattr(store,route.strip('/').replace('-','_'))(payload)
        self.handoff.state.side_effect=lambda channel,chat,stamp=None: store.state({'channel':channel,'chat':str(chat),'stamp':stamp})
        self.handoff.event.side_effect=lambda channel,chat,mid,text,outgoing=False,stamp=None: store.event(
            {'channel':channel,'chat':str(chat),'mid':str(mid),'text':text,'outgoing':outgoing,'stamp':stamp})
        store.request({'channel':'telegram','chat':'11','source':'old','kind':'human','question':'Manager please'})
        store.command({'group':5,'sender':7,'id':20,'reply_to':101,'text':'/takeover'})
        self.feed([message(1,'old unanswered')]);self.worker.tick()
        self.assertEqual(self.status(1),'cancelled')
        self.now=1010
        self.feed([message(2,'/reset',stamp=1010),message(3,'fresh question',stamp=1010)])
        self.worker.tick()
        self.assertEqual(self.chip.sent,[(11,2,RESET_REPLY),(11,3,'reply: fresh question')])
        self.assertEqual(self.model.calls,[([], 'fresh question')])
        self.worker=self.create_worker();self.worker.tick()
        self.assertEqual(len(self.chip.sent),2)
