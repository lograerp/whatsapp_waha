# -*- coding: utf-8 -*-
import re

from markupsafe import Markup, escape

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError


def _digits(number):
    return re.sub(r'\D', '', number or '')


class WahaComposer(models.TransientModel):
    _name = 'waha.composer'
    _description = 'WhatsApp Message Composer'

    # Account and recipient
    wa_account_id = fields.Many2one(
        'waha.account',
        string='WhatsApp Account',
        required=True,
        domain=[('status', '=', 'connected')]
    )
    mobile_number = fields.Char('Phone Number', required=True)
    mobile_number_formatted = fields.Char(
        'Formatted Number',
        compute='_compute_mobile_number_formatted'
    )
    
    # Template
    wa_template_id = fields.Many2one('waha.template', string='Template')
    use_template = fields.Boolean('Use Template', default=False)
    
    # Message content
    body = fields.Text('Message', required=True)
    
    # Attachments
    attachment_ids = fields.Many2many(
        'ir.attachment',
        'waha_composer_ir_attachments_rel',
        'composer_id',
        'attachment_id',
        string='Attachments'
    )
    
    # Related record
    res_model = fields.Char('Related Model')
    res_id = fields.Integer('Related Record ID')
    
    # Preview
    preview_body = fields.Text('Preview', compute='_compute_preview_body')

    @api.depends('mobile_number')
    def _compute_mobile_number_formatted(self):
        """Format phone number"""
        for composer in self:
            if composer.mobile_number:
                try:
                    from odoo.addons.waha.tools.phone_validation import format_phone_number
                    composer.mobile_number_formatted = format_phone_number(composer.mobile_number)
                except Exception:
                    composer.mobile_number_formatted = composer.mobile_number
            else:
                composer.mobile_number_formatted = ''

    @api.depends('body', 'wa_template_id', 'res_model', 'res_id')
    def _compute_preview_body(self):
        """Compute preview of message with variables replaced"""
        for composer in self:
            preview = composer.body or ''
            
            # If using template and have a related record, replace variables
            if composer.wa_template_id and composer.res_model and composer.res_id:
                try:
                    record = self.env[composer.res_model].browse(composer.res_id)
                    preview = composer.wa_template_id._get_formatted_body(record)
                except Exception:
                    pass
            
            composer.preview_body = preview

    @api.onchange('wa_template_id')
    def _onchange_wa_template_id(self):
        """Load template body when template is selected"""
        if self.wa_template_id:
            self.body = self.wa_template_id.body
            self.use_template = True
        else:
            self.use_template = False

    @api.onchange('use_template')
    def _onchange_use_template(self):
        """Clear template when use_template is unchecked"""
        if not self.use_template:
            self.wa_template_id = False

    def action_send_message(self):
        """Send WhatsApp message"""
        self.ensure_one()
        
        if not self.mobile_number:
            raise ValidationError(_('Phone number is required'))
        
        if not self.body:
            raise ValidationError(_('Message body is required'))
        
        # Get body content (already plain text)
        clean_body = (self.preview_body or self.body or '').strip()
        
        if not self.wa_account_id.active or self.wa_account_id.status != 'connected':
            raise UserError(_(
                'The message was not sent: the WhatsApp account "%s" is not connected.',
                self.wa_account_id.name,
            ))

        # Same path as writing in Discuss: checks, message in the chat and send.
        # sudo: who writes from a contact may not be a member of the chat.
        self.attachment_ids.write({'res_model': 'mail.compose.message', 'res_id': 0})
        self._get_whatsapp_channel().sudo().with_context(
            waha_from_composer=True,
            waha_template_id=self.wa_template_id.id,
        ).message_post(
            body=Markup('<br/>').join(escape(clean_body).splitlines()),
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
            attachment_ids=self.attachment_ids.ids,
        )
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Success'),
                'message': _('The WhatsApp message is being sent'),
                'type': 'success',
                'sticky': False,
            }
        }

    def _get_whatsapp_channel(self):
        """Chat of the contact, created if missing.

        WhatsApp usually identifies the chat by LID, not by phone. Writing to
        the phone would open a second chat, so the LID is used when known.
        """
        self.ensure_one()
        phone = _digits(self.mobile_number)
        if not phone:
            raise ValidationError(_('Phone number is required'))
        WahaPartner = self.env['waha.partner'].sudo()
        account_domain = [('wa_account_id', '=', self.wa_account_id.id)]
        contacts = WahaPartner.search(
            account_domain + [('phone_number', 'in', [phone, f'+{phone}', self.mobile_number])])
        record = self.env['res.partner']
        if self.res_model == 'res.partner' and self.res_id:
            record = record.browse(self.res_id)
            if _digits(record.phone) == phone:  # the number may have been edited
                contacts = WahaPartner.search(
                    account_domain + [('partner_id', '=', record.id)]) | contacts
                if not contacts:
                    contacts = WahaPartner.create({
                        'partner_id': record.id,
                        'wa_account_id': self.wa_account_id.id,
                    })
        if not contacts:
            contacts = WahaPartner.find_or_create_by_lid_or_phone(
                phone=phone, wa_account=self.wa_account_id)

        chat_ids = [f'{lid}@lid' for lid in contacts.mapped('lid') if lid] + [f'{phone}@c.us']
        existing = self.env['discuss.channel'].sudo().search([
            ('is_whatsapp', '=', True),
            ('whatsapp_account_id', '=', self.wa_account_id.id),
            ('wa_chat_id', 'in', chat_ids),
        ]).sorted(lambda c: chat_ids.index(c.wa_chat_id))[:1]
        return existing or self.env['discuss.channel'].find_or_create_wa(
            wa_account=self.wa_account_id,
            chat_id=chat_ids[0],
            partner=contacts[:1].partner_id,
        )

    def action_schedule_message(self):
        """Save the message as a draft.

        There is no scheduled sending: someone has to set it to "Sending".
        """
        self.ensure_one()
        
        # Get body content (already plain text)
        clean_body = (self.preview_body or self.body or '').strip()
        
        channel = self._get_whatsapp_channel()

        # Create message in draft state (won't auto-send)
        message_vals = {
            'wa_account_id': self.wa_account_id.id,
            'discuss_channel_id': channel.id,
            'raw_chat_id': channel.wa_chat_id,
            'raw_sender_phone': _digits(self.mobile_number),
            'body': clean_body,
            'message_type': 'outbound',
            'state': 'draft',  # Draft state prevents auto-send
        }
        
        if self.wa_template_id:
            message_vals['wa_template_id'] = self.wa_template_id.id
        
        message = self.env['waha.message'].create(message_vals)
        
        # Handle attachments
        if self.attachment_ids:
            self.attachment_ids.write({
                'res_model': 'waha.message',
                'res_id': message.id,
            })
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Scheduled'),
                'message': _('Message scheduled. Change state to "Sending" to send it.'),
                'type': 'info',
                'sticky': False,
            }
        }
