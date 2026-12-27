# Part of Odoo. See LICENSE file for full copyright and licensing details.

import unittest
from unittest.mock import patch, MagicMock

from odoo.exceptions import ValidationError
from .common import WahaTestCommon

_PARTNER_API = 'odoo.addons.waha.models.waha_partner.WahaApi'
_MSG_API = 'odoo.addons.waha.models.waha_message.WahaApi'


class TestComputeMobileNumberFormatted(WahaTestCommon):
    """_compute_mobile_number_formatted — number shown in the composer."""

    def _make_composer(self, mobile):
        return self.env['waha.composer'].new({
            'wa_account_id': self.account.id,
            'mobile_number': mobile,
            'body': '<p>Hello</p>',
        })

    def test_number_returned_as_is(self):
        composer = self._make_composer('+5491112345678')
        composer._compute_mobile_number_formatted()
        self.assertEqual(composer.mobile_number_formatted, '+5491112345678')

    def test_empty_number_returns_empty_string(self):
        composer = self._make_composer('')
        composer._compute_mobile_number_formatted()
        self.assertEqual(composer.mobile_number_formatted, '')


class TestActionSendMessage(WahaTestCommon):
    """action_send_message — message creation and linking."""

    def _no_waha_data(self, api):
        for name in ('get_lid_by_phone', 'get_phone_by_lid', 'get_contact'):
            getattr(api.return_value, name).return_value = {}

    def _compose_and_send(self, mobile='+5491112345678', body='<p>Hello</p>',
                          res_model=None, res_id=None):
        vals = {
            'wa_account_id': self.account.id,
            'mobile_number': mobile,
            'body': body,
        }
        if res_model:
            vals['res_model'] = res_model
        if res_id:
            vals['res_id'] = res_id

        composer = self.env['waha.composer'].create(vals)
        with patch(_PARTNER_API) as PartnerApi, patch(_MSG_API):
            self._no_waha_data(PartnerApi)
            result = composer.action_send_message()
        return result

    def test_creates_outgoing_message(self):
        count_before = self.env['waha.message'].search_count([
            ('wa_account_id', '=', self.account.id),
        ])
        self._compose_and_send()
        count_after = self.env['waha.message'].search_count([
            ('wa_account_id', '=', self.account.id),
        ])
        self.assertGreater(count_after, count_before)

    def test_message_is_outbound(self):
        self._compose_and_send()
        msg = self.env['waha.message'].search([
            ('wa_account_id', '=', self.account.id),
            ('message_type', '=', 'outbound'),
        ], order='id desc', limit=1)
        self.assertTrue(msg)
        self.assertEqual(msg.state, 'outgoing')

    def test_channel_created_for_number(self):
        self._compose_and_send(mobile='+5491100020001')
        channel = self.env['discuss.channel'].search([
            ('wa_chat_id', '=', '5491100020001@c.us'),
            ('whatsapp_account_id', '=', self.account.id),
        ])
        self.assertTrue(channel)

    def test_text_is_sent_as_written(self):
        text = 'Hola *Ana* & <b>Beto</b>\nsegunda línea\n\nfin'
        composer = self.env['waha.composer'].create({
            'wa_account_id': self.account.id, 'mobile_number': '+5491100020002', 'body': text,
        })
        with patch(_PARTNER_API) as PartnerApi, patch(_MSG_API) as MsgApi:
            self._no_waha_data(PartnerApi)
            MsgApi.return_value.send_text.return_value = {'id': 'composer_1'}
            composer.action_send_message()
            self.send_pending()
            chat_id, sent = MsgApi.return_value.send_text.call_args[0][:2]
        self.assertEqual((chat_id, sent), ('5491100020002@c.us', text))

    def test_message_appears_in_the_chat(self):
        self._compose_and_send(body='Hola', mobile='+5491100020005')
        msg = self.env['waha.message'].search([('wa_account_id', '=', self.account.id)], order='id desc', limit=1)
        self.assertEqual(msg.mail_message_id.model, 'discuss.channel')
        self.assertEqual(msg.mail_message_id.res_id, msg.discuss_channel_id.id)
        self.assertEqual(msg.mail_message_id.author_id, self.env.user.partner_id)
        self.assertIn('Hola', msg.mail_message_id.body)

    def test_uses_the_chat_the_contact_already_has(self):
        """WhatsApp identified the chat by LID: do not open another by phone."""
        self.make_waha_partner(lid='777001')
        channel = self.make_waha_channel(chat_id='777001@lid')
        self._compose_and_send(res_model='res.partner', res_id=self.test_partner.id)
        channels = self.env['discuss.channel'].search([('whatsapp_account_id', '=', self.account.id)])
        self.assertEqual(channels, channel)
        msg = self.env['waha.message'].search([('discuss_channel_id', '=', channel.id)])
        self.assertEqual((msg.raw_chat_id, msg.partner_id), ('777001@lid', self.test_partner))

    def test_phone_with_format_finds_the_contact(self):
        self.test_partner.phone = '+54 9 11 1234-5678'
        contacts = self.env['res.partner'].search_count([])
        self._compose_and_send(
            mobile='+54 9 11 1234-5678', res_model='res.partner', res_id=self.test_partner.id)
        self.assertEqual(self.env['res.partner'].search_count([]), contacts)

    def test_edited_number_is_not_sent_to_the_contact(self):
        self.make_waha_partner(lid='777002')
        self.make_waha_channel(chat_id='777002@lid')
        self._compose_and_send(
            mobile='+5491100020006', res_model='res.partner', res_id=self.test_partner.id)
        msg = self.env['waha.message'].search([('wa_account_id', '=', self.account.id)], order='id desc', limit=1)
        self.assertEqual(msg.raw_chat_id, '5491100020006@c.us')

    def test_user_who_is_not_in_the_chat_can_send(self):
        self.make_waha_partner(lid='777003')
        channel = self.make_waha_channel(chat_id='777003@lid')
        user = self.env['res.users'].create({
            'name': 'Ventas', 'login': 'ventas_waha', 'group_ids': [(4, self.env.ref('waha.group_waha_user').id)],
        })
        composer = self.env['waha.composer'].with_user(user).create({
            'wa_account_id': self.account.id, 'mobile_number': '+5491112345678', 'body': 'Hola',
            'attachment_ids': [(0, 0, {'name': 'a.txt', 'raw': b'hola', 'mimetype': 'text/plain'})],
        })
        with patch(_PARTNER_API) as PartnerApi, patch(_MSG_API):
            self._no_waha_data(PartnerApi)
            composer.action_send_message()
        msg = self.env['waha.message'].search([('discuss_channel_id', '=', channel.id)])
        self.assertEqual(msg.mail_message_id.author_id, user.partner_id)
        self.assertEqual(len(msg.attachment_ids), 1)
        self.assertEqual(len(msg.mail_message_id.attachment_ids), 1)

    def test_contact_messages_action(self):
        self._compose_and_send(res_model='res.partner', res_id=self.test_partner.id)
        action = self.test_partner.action_view_whatsapp_messages()
        found = self.env[action['res_model']].search(action['domain'])
        self.assertEqual(len(found), 1)
        self.assertEqual(self.test_partner.waha_messages_count, 1)

    @unittest.skip('Not implemented in the composer')
    def test_links_to_related_record_chatter(self):
        """With res_model/res_id the message should be posted in the chatter."""
        partner = self.test_partner
        self._compose_and_send(
            mobile='+5491100020003',
            res_model='res.partner',
            res_id=partner.id,
        )
        # Verify a mail.message was posted on the partner
        chatter_msg = self.env['mail.message'].search([
            ('model', '=', 'res.partner'),
            ('res_id', '=', partner.id),
            ('message_type', '=', 'comment'),
        ], order='id desc', limit=1)
        self.assertTrue(chatter_msg)

    def test_returns_success_notification(self):
        result = self._compose_and_send()
        self.assertEqual(result['type'], 'ir.actions.client')
        self.assertEqual(result['tag'], 'display_notification')
        self.assertEqual(result['params']['type'], 'success')

    def test_empty_body_raises_validation_error(self):
        composer = self.env['waha.composer'].new({
            'wa_account_id': self.account.id,
            'mobile_number': '+5491112345678',
            'body': '',
        })
        with self.assertRaises(ValidationError):
            composer.action_send_message()

    def test_missing_mobile_raises_validation_error(self):
        composer = self.env['waha.composer'].new({
            'wa_account_id': self.account.id,
            'mobile_number': '',
            'body': 'Hello',
        })
        with self.assertRaises(ValidationError):
            composer.action_send_message()

    def test_attachment_sets_document_content_type(self):
        attachment = self.env['ir.attachment'].create({
            'name': 'test.pdf',
            'raw': b'fake_pdf_content',
            'mimetype': 'application/pdf',
        })
        composer = self.env['waha.composer'].create({
            'wa_account_id': self.account.id,
            'mobile_number': '+5491100020004',
            'body': 'With attachment',
            'attachment_ids': [(4, attachment.id)],
        })
        with patch(_PARTNER_API) as PartnerApi, patch(_MSG_API):
            self._no_waha_data(PartnerApi)
            composer.action_send_message()
        msg = self.env['waha.message'].search([
            ('raw_sender_phone', '=', '5491100020004'),
            ('wa_account_id', '=', self.account.id),
        ], order='id desc', limit=1)
        self.assertEqual(msg.content_type, 'document')


class TestActionScheduleMessage(WahaTestCommon):
    """action_schedule_message — creates draft without sending."""

    def test_creates_draft_message(self):
        composer = self.env['waha.composer'].create({
            'wa_account_id': self.account.id,
            'mobile_number': '+5491100021001',
            'body': '<p>Scheduled</p>',
        })
        with patch(_PARTNER_API, **{'return_value.get_lid_by_phone.return_value': {}, 'return_value.get_contact.return_value': {}}), patch(_MSG_API) as MockMsgApi:
            composer.action_schedule_message()
        # The WAHA API must never be called for a draft
        MockMsgApi.return_value.send_text.assert_not_called()

    def test_draft_state(self):
        composer = self.env['waha.composer'].create({
            'wa_account_id': self.account.id,
            'mobile_number': '+5491100021002',
            'body': 'Scheduled body',
        })
        with patch(_PARTNER_API, **{'return_value.get_lid_by_phone.return_value': {}, 'return_value.get_contact.return_value': {}}), patch(_MSG_API):
            composer.action_schedule_message()
        msg = self.env['waha.message'].search([
            ('raw_sender_phone', '=', '5491100021002'),
            ('wa_account_id', '=', self.account.id),
        ], order='id desc', limit=1)
        self.assertTrue(msg)
        self.assertEqual(msg.state, 'draft')

    def test_returns_info_notification(self):
        composer = self.env['waha.composer'].create({
            'wa_account_id': self.account.id,
            'mobile_number': '+5491100021003',
            'body': 'Scheduled',
        })
        with patch(_PARTNER_API, **{'return_value.get_lid_by_phone.return_value': {}, 'return_value.get_contact.return_value': {}}), patch(_MSG_API):
            result = composer.action_schedule_message()
        self.assertEqual(result['params']['type'], 'info')
