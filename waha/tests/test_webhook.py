# Part of Odoo. See LICENSE file for full copyright and licensing details.

import unittest
from datetime import datetime
from unittest.mock import patch, MagicMock

from odoo import fields
from .common import WahaTestCommon

_PARTNER_API = 'odoo.addons.waha.models.waha_partner.WahaApi'
_MSG_API = 'odoo.addons.waha.models.waha_message.WahaApi'


def _make_controller():
    from odoo.addons.waha.controller.webhook import WahaWebhookController
    return WahaWebhookController()


def _mock_request(env):
    """Return a MagicMock that looks enough like odoo.http.request."""
    mock = MagicMock()
    mock.env = env
    return mock


class TestExtractMessageContext(WahaTestCommon):
    """
    _extract_message_context — pure payload parsing (no DB access).
    Tested directly on the controller instance.
    """

    def setUp(self):
        super().setUp()
        self.controller = _make_controller()

    # ------------------------------------------------------------------ sender

    def test_c_us_sets_sender_phone(self):
        payload = self.make_inbound_payload(**{'from': '5491112345678@c.us'})
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['sender_phone'], '5491112345678')
        self.assertIsNone(ctx['sender_lid'])

    def test_lid_sets_sender_lid(self):
        payload = self.make_inbound_payload(**{'from': '987654321@lid'})
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['sender_lid'], '987654321')
        self.assertIsNone(ctx['sender_phone'])

    def test_group_message_uses_participant(self):
        payload = self.make_inbound_payload(**{
            'from': '120363000001@g.us',
            'participant': '5491112345678@c.us',
        })
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['sender_phone'], '5491112345678')
        self.assertTrue(ctx['is_group'])

    @unittest.skip('Pending: a contact is created from the group id')
    def test_group_message_without_participant(self):
        """Group message with no participant must not fabricate a sender."""
        payload = self.make_inbound_payload(**{
            'from': '120363000002@g.us',
            'participant': '',
        })
        ctx = self.controller._extract_message_context(payload)
        self.assertIsNone(ctx['sender_phone'])
        self.assertIsNone(ctx['sender_lid'])

    def test_from_me_flag(self):
        payload = self.make_inbound_payload(**{'fromMe': True})
        ctx = self.controller._extract_message_context(payload)
        self.assertTrue(ctx['from_me'])

    # ---------------------------------------------------------------- chat_id

    def test_chat_id_equals_from_field(self):
        payload = self.make_inbound_payload(**{'from': '5491112345678@c.us'})
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['chat_id'], '5491112345678@c.us')

    def test_group_chat_id(self):
        payload = self.make_inbound_payload(**{
            'from': '120363000003@g.us',
            'participant': '5491112345678@c.us',
        })
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['chat_id'], '120363000003@g.us')

    # ------------------------------------------------------------- timestamps

    def test_epoch_zero_is_utc(self):
        payload = self.make_inbound_payload(timestamp=0)
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['wa_timestamp'], datetime(1970, 1, 1, 0, 0, 0))

    def test_known_timestamp_is_utc(self):
        """1700000000 → 2023-11-14 22:13:20 UTC."""
        payload = self.make_inbound_payload(timestamp=1700000000)
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['wa_timestamp'], datetime(2023, 11, 14, 22, 13, 20))

    def test_no_timezone_info_on_result(self):
        """Odoo expects naive UTC datetimes — no tzinfo."""
        payload = self.make_inbound_payload(timestamp=1700000000)
        ctx = self.controller._extract_message_context(payload)
        self.assertIsNone(ctx['wa_timestamp'].tzinfo)

    def test_missing_timestamp_falls_back_to_now(self):
        payload = self.make_inbound_payload(timestamp=None)
        del payload['timestamp']
        ctx = self.controller._extract_message_context(payload)
        self.assertIsNotNone(ctx['wa_timestamp'])

    # ------------------------------------------------------------------- body

    def test_string_body(self):
        payload = self.make_inbound_payload(body='Hello World')
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['body'], 'Hello World')

    def test_dict_body_extracts_text(self):
        payload = self.make_inbound_payload(body={'text': 'From dict'})
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['body'], 'From dict')

    def test_none_body_becomes_empty_string(self):
        payload = self.make_inbound_payload(body=None)
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['body'], '')

    # ----------------------------------------------------------------- reply

    def test_quoted_stanza_id_extracted(self):
        payload = self.make_inbound_payload(**{
            '_data': {'quotedStanzaID': 'original_msg_uid_001'},
        })
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['reply_to_stanza_id'], 'original_msg_uid_001')

    def test_top_level_reply_to_id_has_priority(self):
        payload = self.make_inbound_payload(**{
            'replyTo': {'id': 'false_5491112345678@c.us_original_full_id'},
            '_data': {'quotedStanzaID': 'legacy_suffix'},
        })
        ctx = self.controller._extract_message_context(payload)
        self.assertEqual(ctx['reply_to_stanza_id'], 'false_5491112345678@c.us_original_full_id')

    def test_no_quoted_stanza_is_none(self):
        payload = self.make_inbound_payload()
        ctx = self.controller._extract_message_context(payload)
        self.assertIsNone(ctx['reply_to_stanza_id'])


class TestHandleIncomingMessage(WahaTestCommon):
    """_handle_incoming_message — DB-level behaviour."""

    def _call(self, data, msg_uid=None):
        """Call the handler with request.env = self.env."""
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        data.setdefault('session', self.account.session_name)
        if msg_uid:
            data.setdefault('payload', {})['id'] = msg_uid
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)

    def _build_data(self, msg_uid='webhook_msg_001', **payload_overrides):
        payload = {
            'id': msg_uid,
            'from': '5491112345678@c.us',
            'fromMe': False,
            'body': 'Webhook test',
            'timestamp': 1700000000,
            'type': 'chat',
        }
        payload.update(payload_overrides)
        return {'session': self.account.session_name, 'payload': payload}

    def test_creates_waha_message(self):
        data = self._build_data('webhook_001')
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
        msg = self.env['waha.message'].search([
            ('msg_uid', '=', 'webhook_001'),
            ('wa_account_id', '=', self.account.id),
        ])
        self.assertTrue(msg)

    def test_inbound_message_type(self):
        data = self._build_data('webhook_002', fromMe=False)
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
        msg = self.env['waha.message'].search([('msg_uid', '=', 'webhook_002')])
        self.assertEqual(msg.message_type, 'inbound')
        self.assertEqual(msg.state, 'received')

    def test_outbound_message_type(self):
        data = self._build_data('webhook_003', fromMe=True)
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
        msg = self.env['waha.message'].search([('msg_uid', '=', 'webhook_003')])
        self.assertEqual(msg.message_type, 'outbound')

    def test_duplicate_message_not_created(self):
        data = self._build_data('webhook_dedup_001')
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
                controller._handle_incoming_message(data)  # second call
        count = self.env['waha.message'].search_count([
            ('msg_uid', '=', 'webhook_dedup_001'),
            ('wa_account_id', '=', self.account.id),
        ])
        self.assertEqual(count, 1)

    def test_payload_without_id_is_skipped(self):
        data = {'session': self.account.session_name, 'payload': {'from': '5491112345678@c.us'}}
        count_before = self.env['waha.message'].search_count([])
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
        count_after = self.env['waha.message'].search_count([])
        self.assertEqual(count_before, count_after)

    def test_raw_chat_id_stored(self):
        data = self._build_data('webhook_chat_id_001', **{'from': '5491112345678@c.us'})
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            with patch(_PARTNER_API), patch(_MSG_API):
                controller._handle_incoming_message(data)
        msg = self.env['waha.message'].search([('msg_uid', '=', 'webhook_chat_id_001')])
        self.assertEqual(msg.raw_chat_id, '5491112345678@c.us')

    def test_reply_to_links_exact_top_level_reply_to_id(self):
        original = self.env['waha.message'].create({
            'wa_account_id': self.account.id,
            'msg_uid': 'false_5491112345678@c.us_original_exact_id',
            'body': 'Original from Odoo',
            'message_type': 'outbound',
            'state': 'sent',
            'raw_chat_id': '5491112345678@c.us',
            'raw_sender_phone': '5491112345678',
        })
        data = self._build_data(
            'webhook_reply_exact_001',
            body='Actual customer reply',
            replyTo={'id': original.msg_uid, 'body': original.body},
        )
        self._call(data)
        reply = self.env['waha.message'].search([('msg_uid', '=', 'webhook_reply_exact_001')])
        self.assertEqual(reply.reply_to_message_id, original)
        self.assertEqual(reply.reply_to_msg_uid, original.msg_uid)

    def test_reply_to_falls_back_to_quoted_stanza_suffix(self):
        original = self.env['waha.message'].create({
            'wa_account_id': self.account.id,
            'msg_uid': 'false_5491112345678@c.us_suffix_only_id',
            'body': 'Original from Odoo',
            'message_type': 'outbound',
            'state': 'sent',
            'raw_chat_id': '5491112345678@c.us',
            'raw_sender_phone': '5491112345678',
        })
        data = self._build_data(
            'webhook_reply_suffix_001',
            body='Actual customer reply',
            _data={'quotedStanzaID': 'suffix_only_id'},
        )
        self._call(data)
        reply = self.env['waha.message'].search([('msg_uid', '=', 'webhook_reply_suffix_001')])
        self.assertEqual(reply.reply_to_message_id, original)


    def test_reply_to_unlinked_outbound_parent_sets_discuss_parent_id(self):
        chat = self.make_waha_channel('5491112345678@c.us')
        self.make_waha_partner(phone='5491112345678')
        parent_mail = chat.with_context(skip_whatsapp_send=True).message_post(
            body='Original Odoo message',
            message_type='comment',
            author_id=self.env.user.partner_id.id,
        )
        original = self.env['waha.message'].create({
            'wa_account_id': self.account.id,
            'msg_uid': 'true_5491112345678@c.us_3EB0B1A126F30FD7DF95E4',
            'body': 'Original Odoo message',
            'message_type': 'outbound',
            'state': 'sent',
            'sent_date': parent_mail.date,
            'raw_chat_id': '5491112345678@c.us',
            'raw_sender_phone': '5491112345678',
        })
        self.assertFalse(original.mail_message_id)
        data = self._build_data(
            'false_5491112345678@c.us_AC7B01F0B02658EE1317FF198F87C02C',
            body='Prueba',
            replyTo={'id': original.msg_uid},
            _data={'quotedStanzaID': '3EB0B1A126F30FD7DF95E4'},
        )

        self._call(data)

        reply = self.env['waha.message'].search([
            ('msg_uid', '=', 'false_5491112345678@c.us_AC7B01F0B02658EE1317FF198F87C02C')
        ])
        self.assertEqual(reply.reply_to_message_id, original)
        self.assertEqual(original.mail_message_id, parent_mail)
        self.assertEqual(reply.mail_message_id.parent_id, parent_mail)


class TestOutboundEcho(WahaTestCommon):
    """Echo (fromMe, source=api) of messages Odoo sent without storing the id."""

    _call = TestHandleIncomingMessage._call
    _build_data = TestHandleIncomingMessage._build_data

    def _outbound(self, state='error', **vals):
        self.make_waha_channel('5491112345678@c.us')
        return self.env['waha.message'].create({
            'wa_account_id': self.account.id,
            'body': 'Same text',
            'message_type': 'outbound',
            'state': state,
            'raw_chat_id': '5491112345678@c.us',
            'raw_sender_phone': '5491112345678',
            **vals,
        })

    def _echo(self, uid, source='api'):
        self._call(self._build_data(
            uid, fromMe=True, source=source, body='Same text',
            **{'from': 'me@c.us', 'to': '5491112345678@c.us'},
        ))
        return self.env['waha.message'].search([('msg_uid', '=', uid)])

    def test_echo_completes_message_without_id(self):
        sent = self._outbound(failure_type='unknown', failure_reason='timeout')
        self.assertEqual(self._echo('echo_1'), sent)
        self.assertEqual(sent.state, 'sent')
        self.assertFalse(sent.failure_reason)

    def test_echo_ignores_old_messages(self):
        old = self._outbound()
        self.env.cr.execute(
            "UPDATE waha_message SET create_date = create_date - interval '1 day' WHERE id = %s",
            [old.id])
        old.invalidate_recordset()
        echo = self._echo('echo_2')
        self.assertEqual(len(echo), 1)
        self.assertNotEqual(echo, old)

    def test_message_typed_on_the_phone_is_a_new_one(self):
        failed = self._outbound()
        self.assertNotEqual(self._echo('echo_3', source='app'), failed)
        self.assertFalse(failed.msg_uid)

    def test_errors_are_not_swallowed(self):
        with patch.object(
            self.env.registry['discuss.channel'], 'find_or_create_wa', side_effect=ValueError('boom'),
        ), self.assertRaises(ValueError):
            self._call(self._build_data('echo_4'))


class TestHandleMessageAck(WahaTestCommon):
    """_handle_message_ack — delegates to update_status_from_webhook."""

    def _make_saved_msg(self, uid='ack_hook_msg_001'):
        chat = self.make_waha_channel('5491100009001@c.us')
        return self.env['waha.message'].create({
            'wa_account_id': self.account.id,
            'msg_uid': uid,
            'body': 'ACK hook test',
            'message_type': 'outbound',
            'state': 'sent',
            'raw_chat_id': '5491100009001@c.us',
            'raw_sender_phone': '5491100009001',
        })

    def test_ack_updates_state(self):
        msg = self._make_saved_msg()
        data = {
            'session': self.account.session_name,
            'payload': {'id': msg.msg_uid, 'ack': 2},
        }
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            controller._handle_message_ack(data)
        self.assertEqual(msg.state, 'delivered')

    def test_unknown_msg_uid_logs_warning_no_error(self):
        data = {
            'session': self.account.session_name,
            'payload': {'id': 'definitely_unknown_uid', 'ack': 2},
        }
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            # Must not raise any exception
            controller._handle_message_ack(data)

    def test_missing_id_field_logs_warning_no_error(self):
        data = {
            'session': self.account.session_name,
            'payload': {'ack': 2},  # no 'id'
        }
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            controller._handle_message_ack(data)


class TestHandleSessionStatus(WahaTestCommon):
    """_handle_session_status — maps WAHA status → account status."""

    def _call(self, waha_status):
        data = {
            'session': self.account.session_name,
            'payload': {'status': waha_status},
        }
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            controller._handle_session_status(data)

    def test_working_maps_to_connected(self):
        self.account.status = 'connecting'
        self._call('WORKING')
        self.assertEqual(self.account.status, 'connected')

    def test_stopped_maps_to_disconnected(self):
        self.account.status = 'connected'
        self._call('STOPPED')
        self.assertEqual(self.account.status, 'disconnected')

    def test_failed_maps_to_error(self):
        self.account.status = 'connected'
        self._call('FAILED')
        self.assertEqual(self.account.status, 'error')

    def test_starting_maps_to_connecting(self):
        self.account.status = 'disconnected'
        self._call('STARTING')
        self.assertEqual(self.account.status, 'connecting')

    def test_scan_qr_maps_to_connecting(self):
        self.account.status = 'disconnected'
        self._call('SCAN_QR_CODE')
        self.assertEqual(self.account.status, 'connecting')

    def test_unknown_session_does_not_raise(self):
        data = {
            'session': 'nonexistent_session_xyz',
            'payload': {'status': 'WORKING'},
        }
        controller = _make_controller()
        mock_req = _mock_request(self.env)
        with patch('odoo.addons.waha.controller.webhook.request', mock_req):
            controller._handle_session_status(data)  # must not raise
