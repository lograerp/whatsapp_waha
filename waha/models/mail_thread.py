# -*- coding: utf-8 -*-
from odoo import models, _
from odoo.exceptions import AccessError, UserError


class MailThread(models.AbstractModel):
    _inherit = 'mail.thread'

    def message_post(self, **kwargs):
        """Send to WhatsApp what internal users write in a WhatsApp channel."""
        if (
            self._name != 'discuss.channel'
            or self.env.context.get('skip_whatsapp_send')
            or not self.is_whatsapp
            or not (
                self.env.context.get('waha_from_composer')  # also automations (OdooBot)
                or self._is_whatsapp_user_message(kwargs)
            )
        ):
            return super().message_post(**kwargs)

        # Before posting: a message that stays in Odoo looks as if it was sent.
        self._check_can_send_whatsapp()
        result = super().message_post(**kwargs)
        self._create_whatsapp_message(result, kwargs)
        return result

    def _is_whatsapp_user_message(self, values):
        """Only comments of active internal users go to WhatsApp: no system
        notifications, bots, portal users or external contacts."""
        if values.get('message_type', 'notification') != 'comment':
            return False
        author = self.env['res.partner'].browse(values.get('author_id')) or self.env.user.partner_id
        if author == self.env.ref('base.partner_root', raise_if_not_found=False):
            return False
        return bool(author.sudo().user_ids.filtered(lambda u: not u.share and u.active))

    def _check_can_send_whatsapp(self):
        self.ensure_one()
        user = self.env.user
        if not user._is_superuser() and not user.has_group('waha.group_waha_user'):
            raise AccessError(_(
                'The message was not sent: you do not have permission to write by WhatsApp. '
                'Ask an administrator for the WAHA user permission.'
            ))
        channel = self.sudo()
        if not channel.whatsapp_account_id:
            raise UserError(_('The message was not sent: this chat has no WhatsApp account.'))
        # Archived accounts keep their last status (e.g. in a copy for tests).
        if not channel.whatsapp_account_id.active or channel.whatsapp_account_id.status != 'connected':
            raise UserError(_(
                'The message was not sent: the WhatsApp account "%s" is not connected.',
                channel.whatsapp_account_id.name,
            ))
        if not channel.wa_chat_id:
            raise UserError(_('The message was not sent: this chat has no WhatsApp number or group.'))

    def _create_whatsapp_message(self, mail_message, kwargs):
        """Create the waha.message; it is sent after the commit."""
        self.ensure_one()
        chat_id = self.wa_chat_id or ''
        values = {
            'wa_account_id': self.sudo().whatsapp_account_id.id,
            'discuss_channel_id': self.id,
            'message_type': 'outbound',
            'content_type': self._get_whatsapp_content_type(mail_message.attachment_ids[:1]),
            'state': 'outgoing',
            'body': kwargs.get('body') or '',
            'raw_chat_id': chat_id,
            # Linked here to prevent a second Discuss message
            'mail_message_id': mail_message.id,
            'wa_template_id': self.env.context.get('waha_template_id', False),
        }
        # The recipient is the chat itself, not one of the channel members.
        # A group has no contact: its id is not a phone number.
        recipient, _sep, server = chat_id.partition('@')
        if server != 'g.us':
            values['raw_sender_lid' if server == 'lid' else 'raw_sender_phone'] = recipient

        if kwargs.get('parent_id'):
            parent = self.env['waha.message'].sudo().search([
                ('mail_message_id', '=', kwargs['parent_id']),
            ], limit=1)
            if parent.msg_uid:
                values['reply_to_message_id'] = parent.id
                values['reply_to_msg_uid'] = parent.msg_uid

        waha_message = self.env['waha.message'].sudo().create(values)
        for attachment in mail_message.attachment_ids.sorted('id'):
            attachment.sudo().copy({
                'res_model': 'waha.message',
                'res_id': waha_message.id,
            })
        return waha_message

    def _get_whatsapp_content_type(self, attachment):
        if not attachment:
            return 'text'
        kind = (attachment.mimetype or '').split('/')[0]
        return kind if kind in ('image', 'video', 'audio') else 'document'

    def action_send_whatsapp(self):
        """Open the composer. Its message is not added to this record's chatter."""
        self.ensure_one()
        
        return {
            'name': _('Send WhatsApp Message'),
            'type': 'ir.actions.act_window',
            'res_model': 'waha.composer',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_res_model': self._name,
                'default_res_id': self.id,
            }
        }
