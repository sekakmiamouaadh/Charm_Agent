"""One bounded semantic review; every direct command keeps its own authority fence."""
import copy
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, home_tools, intent, quota
from ..models import DeviceActionExecution, DeviceCommand, HomeAssistantConnection, HomeAssistantEntity, HomeDevice, TokenReservation


@override_settings(HINDSIGHT_URL="")
class BatchInterpretationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('batch-review-owner', email='batch@example.com')
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.devices = [HomeDevice.objects.create(user=self.user, installation_id=uuid4(), node_id=str(index),
            name=name, is_on=True, observed_at=timezone.now()) for index, name in enumerate(('Desk lamp', 'Office lamp'), 1)]
        self.calls = [self.call(device) for device in self.devices]
        self.context = [{'role':'user','content':'I am finished in the office.'},
            {'role':'assistant','content':'Would you like the Desk lamp and Office lamp off now?'},
            {'role':'user','content':'Yes, switch both off, please.'}]
        self.request = SimpleNamespace(user=self.user, session={})

    def call(self, device):
        return {'id':str(uuid4()),'type':'function','function':{'name':'control_home_device',
            'arguments':json.dumps({'device_id':str(device.pk),'action':'power','value':0})}}

    def decision_event(self, messages, overrides=None):
        payload = json.loads(messages[-1]['content'])
        rows = [{'call_id':action['call_id'],'binding':action['binding'],
                 'decision':'allow','reason':'matched'} for action in payload['actions']]
        if overrides:
            overrides(rows)
        return {'type':'complete','completion':deepseek.Completion(json.dumps({'decisions':rows}),40,10)}

    def model(self, *, overrides=None, review_hook=None):
        def provider(messages, *args, **kwargs):
            if kwargs.get('json_output'):
                event = self.decision_event(messages, overrides)
                if review_hook:
                    review_hook()
                return iter([event])
            if kwargs.get('tools') and messages[-1]['role'] != 'tool':
                return iter([{'type':'tool_calls','calls':copy.deepcopy(self.calls),'usage':(10,3),'reasoning_content':''}])
            return iter([{'type':'complete','completion':deepseek.Completion('The requested changes were sent.',20,5)}])
        return provider

    def test_owned_proposals_share_dialogue_and_inventory_without_losing_bindings(self):
        prepared = intent.prepare_batch_review(self.user.pk, self.context, self.calls)
        payload = json.loads(prepared.messages[-1]['content'])
        self.assertEqual(payload['shared_context']['conversation_context'],self.context)
        self.assertEqual(payload['shared_context']['latest_user_request'],self.context[-1]['content'])
        self.assertEqual(len(payload['shared_context']['owned_devices']),2)
        self.assertEqual(len(payload['actions']),2)
        self.assertNotIn('owned_devices',payload['actions'][0])
        for index, action in enumerate(payload['actions']):
            self.assertEqual(action['binding'],prepared.bindings[index])
            self.assertEqual(action['proposed_arguments']['device_id'],str(self.devices[index].pk))
            self.assertEqual(json.loads(prepared.arguments[index]),action['proposed_arguments'])
        first, _ = intent.prepare_review(self.user.pk,self.context,self.calls[0]['function']['name'],self.calls[0]['function']['arguments'])
        second, _ = intent.prepare_review(self.user.pk,self.context,self.calls[1]['function']['name'],self.calls[1]['function']['arguments'])
        self.assertLess(len(json.dumps(prepared.messages)),len(json.dumps(first.messages))+len(json.dumps(second.messages)))

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_two_controls_use_one_paid_review_then_serial_latches_and_exact_execution_keys(self, executor, provider):
        order=[]
        provider.side_effect=self.model(review_hook=lambda:order.append('complete review'))
        def run(_owner, call, *, execution_key):
            self.assertEqual(order[-1],'latch')
            order.append(json.loads(call['function']['arguments'])['device_id'])
            return json.dumps({'command_id':str(uuid4()),'device':'Fixture lamp','action':'power','requested_value':0,'status':'queued'})
        executor.side_effect=run
        result=deepseek.agent_answer(self.context,2400,user_id=self.user.pk,step_budget=quota.StepBudget(self.request),
            before_mutation=lambda:order.append('latch'),request_id='stable-owned-batch-turn')
        self.assertEqual(order,['complete review','latch',str(self.devices[0].pk),'latch',str(self.devices[1].pk)])
        self.assertEqual(provider.call_count,3)  # acting model, ONE review, final answer
        self.assertEqual(TokenReservation.objects.count(),3)
        self.assertEqual((result.prompt_tokens,result.completion_tokens),(70,18))
        self.assertEqual(quota.snapshot(self.request)['held_tokens'],0)
        self.assertTrue(all(call.kwargs['thinking'] for call in provider.call_args_list))
        self.assertNotEqual(executor.call_args_list[0].kwargs['execution_key'],executor.call_args_list[1].kwargs['execution_key'])

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_one_clarified_action_cannot_be_authorized_by_the_other_allow(self, executor, provider):
        provider.side_effect=self.model(overrides=lambda rows:rows[0].update(decision='clarify',reason='ambiguous_target'))
        executor.return_value=json.dumps({'command_id':'fixture','device':'Office lamp','action':'power','requested_value':0,'status':'queued'})
        result=deepseek.agent_answer(self.context,2400,user_id=self.user.pk)
        executor.assert_called_once()
        self.assertEqual(json.loads(executor.call_args.args[1]['function']['arguments'])['device_id'],str(self.devices[1].pk))
        self.assertTrue(result.needs_confirmation)

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_any_missing_duplicate_or_wrong_binding_blocks_the_entire_incomplete_review(self, executor, provider):
        corruptions=[lambda rows:rows.pop(),lambda rows:rows[1].update(call_id='0'),
            lambda rows:rows[0].update(binding='0'*64),lambda rows:rows[0].update(call_id='9'),
            lambda rows:rows[0].update(extra='ignore this')]
        for corrupt in corruptions:
            with self.subTest(corrupt=corrupt):
                provider.side_effect=self.model(overrides=corrupt)
                executor.reset_mock()
                deepseek.agent_answer(self.context,2400,user_id=self.user.pk)
                executor.assert_not_called()
        self.assertFalse(DeviceCommand.objects.exists())

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_incomplete_decision_never_executes_even_if_it_contains_valid_allow_rows(self, executor, provider):
        def truncated(messages,*args,**kwargs):
            event=self.decision_event(messages)
            event['completion']=replace(event['completion'],finish_reason='length')
            return iter([event])
        provider.side_effect=truncated
        results, terminal=deepseek.review_mutations(self.user.pk,self.context,self.calls)
        self.assertEqual(terminal.finish_reason,'length')
        self.assertTrue(all(blocked for _,_,blocked in results))
        executor.assert_not_called()

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_new_human_input_after_review_prevents_every_command(self, executor, provider):
        active=[True]
        provider.side_effect=self.model(review_hook=lambda:active.__setitem__(0,False))
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.agent_answer(self.context,2400,user_id=self.user.pk,should_continue=lambda:active[0])
        self.assertEqual(caught.exception.code,'stale_turn')
        executor.assert_not_called()

    @patch.object(deepseek,'stream_completion')
    @patch.object(deepseek,'run_agent_tool')
    def test_account_revocation_after_review_prevents_every_command(self, executor, provider):
        provider.side_effect=self.model(review_hook=lambda:get_user_model().objects.filter(pk=self.user.pk).update(is_active=False))
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.agent_answer(self.context,2400,user_id=self.user.pk)
        self.assertEqual(caught.exception.code,'access_revoked')
        executor.assert_not_called()

    def test_same_target_named_target_scheduled_or_mixed_tools_keep_existing_review_path(self):
        variants=[self.calls[:1],self.calls*3,[self.calls[0],self.calls[0]],
            [self.calls[0],{'function':{'name':'control_home_light','arguments':json.dumps({'device_id':str(self.devices[0].pk),'value':1})}}],
            [self.calls[0],{'function':{'name':'schedule_action','arguments':'{}'}}],
            [self.calls[0],{'function':{'name':'list_home_devices','arguments':'{}'}}],
            [self.calls[0],{'function':{'name':'control_home_device','arguments':'{"device_id":"Office lamp"}'}}]]
        for calls in variants:
            self.assertFalse(intent.can_batch_review(calls))

    def test_foreign_target_cannot_enter_a_batch(self):
        other=get_user_model().objects.create_user('batch-foreign')
        foreign=HomeDevice.objects.create(user=other,installation_id=uuid4(),node_id='3',name='Private lamp')
        self.assertIsNone(intent.prepare_batch_review(self.user.pk,self.context,[self.calls[0],self.call(foreign)]))

    def test_cross_system_batch_retains_each_owned_subject_and_exact_service_data(self):
        connection=HomeAssistantConnection.objects.create(user=self.user,installation_id=uuid4(),last_seen_at=timezone.now(),
            services={'light':{'turn_off':{'target':True,'fields':{}}}})
        entity=HomeAssistantEntity.objects.create(connection=connection,entity_id='light.fixture',domain='light',
            name='HA lamp',state='on',observed_at=timezone.now())
        ha={'id':'ha','type':'function','function':{'name':'control_home_assistant_entity','arguments':json.dumps({
            'entity_id':str(entity.pk),'service':'turn_off','data':{}})}}
        prepared=intent.prepare_batch_review(self.user.pk,self.context,[self.calls[0],ha])
        payload=json.loads(prepared.messages[-1]['content'])
        self.assertEqual(payload['actions'][1]['subject']['entity_id'],'light.fixture')
        self.assertEqual(payload['actions'][1]['proposed_arguments']['service'],'turn_off')
        self.assertTrue(payload['shared_context']['inventory_complete'])

    @patch.object(home_tools,'COMMAND_RECEIPT_WAIT_SECONDS',0)
    @patch.object(deepseek,'stream_completion')
    def test_reconnected_batched_request_keeps_existing_at_most_once_action_ledger(self, provider):
        provider.side_effect=self.model()
        for replay in range(2):
            self.calls=[{**call,'id':str(uuid4())} for call in self.calls]
            deepseek.agent_answer(self.context,2400,user_id=self.user.pk,request_id='same-owned-input')
        self.assertEqual(DeviceCommand.objects.count(),2)
        self.assertEqual(DeviceActionExecution.objects.count(),2)
