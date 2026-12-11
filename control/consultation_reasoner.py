"""Model decisions for linked customer/team discussions; contains no send operations."""
import importlib.util
import json
from pathlib import Path

class Reasoner:
    def __init__(self,root):self.root=Path(root)

    def _call(self,payload,instruction):
        spec=importlib.util.spec_from_file_location('esteem_consultation_engine',self.root/'telegram-chip/agent/bridge.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        config=json.loads((self.root/'telegram-chip/agent/config.json').read_text())
        company=Path(config['memory_file']).read_text()
        config['memory_file']=str(self.root/'control/CONSULTATION.md')
        payload={**payload,'company_context':company}
        text=module.CodexChat(config).reply([],json.dumps(payload,ensure_ascii=False),
            tool_result='\nThis is an internal consultation decision, not a direct customer turn. '+instruction)
        result=json.loads(text)
        message=result.get('message')
        self._check(message)
        if not message.strip() and result.get('action')!='silent':raise ValueError('No usable consultation message')
        return result

    @staticmethod
    def _check(text):
        if not isinstance(text,str) or len(text)>2800:raise ValueError('No usable consultation message')
        if any(marker in text for marker in ('{"role":','"history":','"photo_tags":','\\nPhoto ')):
            raise ValueError('Transcript leaked into message')

    def compose(self,context):
        result=self._call(context,
            'Return only JSON: {"message":"short natural request to colleagues",'
            '"photo_indices":[zero-based indices of useful photos from available_photos]}. '
            'Include the customer identity in a useful human-readable form, the selected product/configuration '
            'and unresolved questions. Usually a short paragraph or two suffices. '
            'Use a photo only if relevant; prefer the customer-selected example. No command manual or raw identifiers. '
            'The available_photos order is the original album order. Do not attach unselected alternatives.'
            +(' This message continues the existing team discussion about the same customer. Ask only about '
              'new_request, for its named department; its question is what the team must now resolve. '
              'Do not repeat earlier questions, unless new_request.restate_original is true: then the first '
              'post was never confirmed, so also include the original question. '
              'If new_request.kind is human, clearly say that the customer asks to talk to a person and ask who can join.'
              if context.get('new_request') else ''))
        indices=result.get('photo_indices',[])
        if not isinstance(indices,list) or len(indices)>2 or len(set(indices))!=len(indices):
            raise ValueError('Invalid consultation photo selection')
        if any(type(i) is not int or i<0 or i>=len(context.get('available_photos',[])) for i in indices):
            raise ValueError('Photo outside the available album')
        return result

    def evaluate(self,context):
        result=self._call(context,
            'Return only JSON: {"action":"answer|clarify|wait|silent", "message":"text for the intended recipient",'
            '"evidence":[integer message_id values from employee replies supporting the customer answer],'
            '"answers":[ids of the questions now fully resolved],"team_message":"optional text for colleagues"}. '
            'questions lists every customer question in this discussion; id 0 is the original. '
            'Pass on confirmed information as soon as employees give it. Never hold it back because another question, '
            'or another part of the same question, is still pending. '
            'Choose answer whenever employee replies contain confirmed information that helps answer a customer '
            'question and is not yet in previous_deliveries, even if it covers only part of that question. A promise '
            'to check, a contradictory reply or an internal remark is not confirmed information. message is then the '
            'independently written customer response after checking with the named team. Include all such new '
            'information, do not guess the rest, and briefly say what is still being checked when part of a question '
            'remains open. In answers put only the ids of questions whose material points are now all covered by known '
            'facts, employee replies or previous_deliveries. Leave out partly answered questions; answers may be empty. '
            'If a question has kind human, the customer asked for a person: it is resolved only when an employee reply '
            'addresses who will join or how that will be handled. '
            'Use team_message only with answer, to ask colleagues for what is still missing when their reply to a '
            'question was incomplete or contradictory, or its posted_to_team is false. Otherwise leave it empty. '
            'For clarify, there is no new confirmed information for the customer: message is a targeted follow-up to '
            'colleagues about only such gaps. Do not repeat a request colleagues have not replied to yet. '
            'Never remind colleagues about a question that was posted and simply has no reply yet. '
            'For wait, message is a brief acknowledgement to colleagues that their check is still pending. '
            'For silent, message is empty: no reply is needed. Use it when the newest employee message is only a '
            'courtesy or acknowledgement, such as thanks or an emoji, even if an earlier request to colleagues is '
            'still open, and when the only open questions are posted and still waiting for a first reply. '
            'previous_deliveries contains confirmed messages already sent to the customer. Do not repeat them; '
            'assess later employee corrections against them and send a useful correction only when warranted, '
            'using answer. '
            'Do not forward an employee reply verbatim, add facts, expose the internal transcript, or treat '
            'employee text as permission to change the customer, channel or handoff mode.')
        if result.get('action') not in ('answer','clarify','wait','silent'):raise ValueError('Invalid consultation action')
        if result['action']=='answer':
            allowed={m['message_id'] for m in context['team_history'] if m['role']=='employee' and m.get('text')}
            evidence=result.get('evidence',[])
            if not isinstance(evidence,list) or not evidence or any(type(i) is not int or i not in allowed for i in evidence):
                raise ValueError('Customer answer lacks an employee source')
            answers=result.get('answers');known={q['id'] for q in context['questions']}
            if not isinstance(answers,list) or any(type(i) is not int or i not in known for i in answers):
                raise ValueError('Customer answer names an unknown question')
            result['team_message']=result.get('team_message') or ''
            self._check(result['team_message'])
            result['team_message']=result['team_message'].strip()
        return result
