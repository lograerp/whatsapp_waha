# Part of Odoo. See LICENSE file for full copyright and licensing details.

import base64
import html
import logging
import os
import re
from datetime import datetime, timedelta
from functools import partial
from html.parser import HTMLParser

from psycopg2 import IntegrityError

from odoo import SUPERUSER_ID, models, fields, api, _
from odoo.exceptions import ValidationError, UserError
from odoo.addons.mail.tools.discuss import Store
from odoo.addons.waha.tools.waha_api import WahaApi
from odoo.modules.registry import Registry

_logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTML → WhatsApp markdown converter
# ---------------------------------------------------------------------------
# Odoo Discuss stores rich text as HTML.  WhatsApp uses its own lightweight
# markdown (*bold*, _italic_, ~strike~, `code`, bullet lists, newlines).
# Simply stripping tags loses all formatting; this converter preserves it.

class _WaHtmlParser(HTMLParser):
    """SAX-style parser that converts Odoo HTML to WhatsApp markdown."""

    # Inline tags whose open/close both wrap the content with a marker.
    _INLINE = {
        'strong': '*', 'b': '*',
        'em': '_', 'i': '_',
        'del': '~', 's': '~', 'strike': '~',
        'code': '`',
    }

    def __init__(self):
        # convert_charrefs=True decodes &amp; &nbsp; etc. automatically
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._in_pre = False
        self._in_blockquote = False

    # -- tag handlers --------------------------------------------------------

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == 'br':
            self._parts.append('\n')
        elif t in ('p', 'div', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            # Inside a blockquote the '> ' marker already started the line;
            # suppress the leading newline so we don't get "> \ntext".
            if not self._in_blockquote and self._parts and not self._parts[-1].endswith('\n'):
                self._parts.append('\n')
        elif t == 'li':
            self._parts.append('• ')
        elif t == 'pre':
            self._in_pre = True
            self._parts.append('```\n')
        elif t == 'blockquote':
            self._in_blockquote = True
            if self._parts and not self._parts[-1].endswith('\n'):
                self._parts.append('\n')
            self._parts.append('> ')
        elif t in self._INLINE:
            self._parts.append(self._INLINE[t])
        # <a>, <ul>, <ol>, <span>, <table>, <td>, etc. → just render content

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == 'blockquote':
            self._in_blockquote = False
            if self._parts and not self._parts[-1].endswith('\n'):
                self._parts.append('\n')
        elif t in ('p', 'div', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li'):
            if not self._in_blockquote:
                self._parts.append('\n')
        elif t == 'pre':
            self._in_pre = False
            self._parts.append('\n```')
        elif t in self._INLINE:
            self._parts.append(self._INLINE[t])

    def handle_data(self, data):
        # &nbsp; becomes \xa0 after convert_charrefs — normalise to regular space
        self._parts.append(data.replace('\xa0', ' '))

    # -- result --------------------------------------------------------------

    def get_text(self):
        text = ''.join(self._parts)
        # Collapse 3+ consecutive newlines → 2 (single blank line max)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()


def _html_to_whatsapp(html_body):
    """Convert Odoo HTML rich text to WhatsApp markdown plain text.

    Mapping:
        <strong>/<b>        → *bold*
        <em>/<i>            → _italic_
        <del>/<s>/<strike>  → ~strikethrough~
        <code>              → `code`
        <pre>               → ```block```
        <br>, </p>, </div>  → newline
        <li>                → bullet (•)
        <blockquote>        → > prefix
        everything else     → text content only (tags stripped)
    """
    if not html_body:
        return ''
    parser = _WaHtmlParser()
    parser.feed(html_body)
    return parser.get_text()
# ---------------------------------------------------------------------------


class WahaMessage(models.Model):
    """
    WAHA Message - Manages WhatsApp messages
    
    Responsibilities:
    - Store message content and metadata
    - Send messages through WAHA API
    - Update message status (sent, delivered, read, failed)
    - Post in the Discuss channel (mail.message) what arrives from WhatsApp
    - Handle message attachments (media)
    - Link to discuss.channel and res.partner
    
    Delegates:
    - Conversation management → discuss.channel (channel_type='waha')
    - Contact management → waha.partner
    """
    _name = 'waha.message'
    _description = 'WhatsApp Message'
    _order = 'wa_timestamp desc, id desc'
    _rec_name = 'msg_uid'

    # ============================================================
    # FIELDS
    # ============================================================
    
    # Core identification
    msg_uid = fields.Char(
        string="WhatsApp Message ID",
        compute='_compute_msg_uid',
        store=True,
        readonly=False,
        index=True,
        help="Message identifier given by WAHA. Empty until WAHA accepts the message."
    )
    
    wa_account_id = fields.Many2one(
        'waha.account',
        string="WhatsApp Account",
        required=True,
        ondelete='cascade',
        index=True
    )
    
    # Message direction and type
    message_type = fields.Selection([
        ('outbound', 'Outbound'),
        ('inbound', 'Inbound')
    ], string="Direction", required=True, default='outbound', index=True)
    
    content_type = fields.Selection([
        ('text', 'Text'),
        ('image', 'Image'),
        ('video', 'Video'),
        ('audio', 'Audio'),
        ('document', 'Document'),
        ('sticker', 'Sticker'),
        ('location', 'Location'),
    ], string="Content Type", compute='_compute_content_type', store=True, readonly=False, default='text')
    
    # Message state
    state = fields.Selection([
        ('draft', 'Draft'),
        ('outgoing', 'Sending'),
        ('sent', 'Sent'),
        ('delivered', 'Delivered'),
        ('read', 'Read'),
        ('received', 'Received'),
        ('error', 'Failed'),
        ('cancel', 'Cancelled')
    ], string="State", default='draft', required=True, index=True)
    
    failure_type = fields.Selection([
        ('account', 'Account Error'),
        ('phone_invalid', 'Invalid Phone Number'),
        ('contact_not_found', 'Contact Not in WhatsApp'),
        ('network', 'Network Error'),
        ('unknown', 'Unknown Error')
    ], string="Failure Type")
    
    failure_reason = fields.Text(string="Failure Reason")
    
    # Content
    body = fields.Text(string="Message Content", required=True)
    
    # Raw WAHA identifiers (used to compute relationships)
    raw_chat_id = fields.Char(
        string="Raw Chat ID",
        help="Original chat ID from WAHA (e.g., 123456@c.us or 123456@g.us)"
    )
    
    raw_sender_lid = fields.Char(
        string="Raw Sender LID",
        help="WhatsApp LID (identifier that hides the phone number) of the other party: the sender if inbound, the recipient if outbound"
    )
    
    raw_sender_phone = fields.Char(
        string="Raw Sender Phone",
        help="Phone number, digits only, of the other party: the sender if inbound, the recipient if outbound. Empty when writing to a group from Odoo."
    )
    
    # Links to other models (computed automatically)
    discuss_channel_id = fields.Many2one(
        'discuss.channel',
        string="Discuss Channel",
        compute='_compute_discuss_channel_id',
        store=True,
        readonly=False,
        ondelete='set null',
        index=True,
        help="WhatsApp conversation channel (discuss.channel) this message belongs to"
    )
    
    waha_partner_id = fields.Many2one(
        'waha.partner',
        string="WAHA Contact",
        compute='_compute_waha_partner_id',
        store=True,
        readonly=False,
        ondelete='set null',
        index=True,
        help="WhatsApp contact who sent or received this message (empty when writing to a group from Odoo)"
    )
    
    partner_id = fields.Many2one(
        'res.partner',
        string="Contact",
        related='waha_partner_id.partner_id',
        store=True,
        readonly=True,
        help="Contact who sent/received this message (from WAHA partner)"
    )
    
    mail_message_id = fields.Many2one(
        'mail.message',
        string="Discuss Message",
        compute='_compute_mail_message_id',
        store=True,
        readonly=False,
        ondelete='set null',
        help="Message shown in the Discuss channel. Created for what arrives from WhatsApp; what is written in Discuss is already linked."
    )
    
    # Reply handling
    reply_to_message_id = fields.Many2one(
        'waha.message',
        string="Reply To",
        ondelete='set null',
        help="Original message this is replying to"
    )
    
    reply_to_msg_uid = fields.Char(
        string="Reply To Message UID",
        help="WAHA message UID to reply to"
    )
    
    # Attachments
    attachment_ids = fields.One2many(
        'ir.attachment',
        'res_id',
        domain=[('res_model', '=', 'waha.message')],
        string="Attachments"
    )
    
    # Timestamps
    wa_timestamp = fields.Datetime(
        string="WhatsApp Timestamp",
        help="Original timestamp from WhatsApp"
    )
    
    sent_date = fields.Datetime(string="Sent Date")
    delivered_date = fields.Datetime(string="Delivered Date")
    read_date = fields.Datetime(string="Read Date")
    
    # Metadata
    participant_id = fields.Char(
        string="Participant ID",
        help="For group messages: WhatsApp ID of the sender"
    )
    
    raw_payload = fields.Json(
        string="Raw WAHA Payload",
        help="Complete JSON payload from WAHA webhook"
    )
    
    sent_from_device = fields.Boolean(
        string="Sent from Device",
        default=False,
        help="True when this outbound message was sent directly from a physical device "
             "(not dispatched by Odoo through the WAHA API). "
             "These messages are stored for visibility only — they must never be re-sent."
    )

    attachment_msg_uids = fields.Json(
        string="Attachment Message UIDs",
        help="List of WAHA message IDs for each individual attachment sent in a "
             "multi-attachment message. Used to deduplicate webhook echoes when a "
             "single Odoo message triggers multiple WAHA sends."
    )

    wa_template_id = fields.Many2one(
        'waha.template',
        string="Template",
        ondelete='set null',
        index='btree_not_null',
    )

    active = fields.Boolean(default=True)

    _unique_msg_uid = models.UniqueIndex(
        "(msg_uid, wa_account_id) WHERE msg_uid IS NOT NULL AND msg_uid != ''",
        "Each WhatsApp message ID must be unique per account.",
    )
    
    @api.constrains('discuss_channel_id', 'mail_message_id')
    def _check_chat_channel_consistency(self):
        """
        The Discuss message must be in the channel of its waha.message.
        
        It does not prevent a chat from having two channels.
        """
        for message in self:
            if not message.discuss_channel_id or not message.mail_message_id:
                continue
            
            # Get the channel from mail_message
            message_channel = message.mail_message_id.model == 'discuss.channel' and \
                            self.env['discuss.channel'].browse(message.mail_message_id.res_id)
            
            if not message_channel:
                continue
            
            # Validate they match
            if message_channel.id != message.discuss_channel_id.id:
                raise ValidationError(_(
                    'Message consistency error: Messages from chat "%s" (ID: %s) must all be in the same discuss channel.\n'
                    'Expected channel: "%s" (ID: %s)\n'
                    'Found channel: "%s" (ID: %s)\n\n'
                    'All messages from the same WhatsApp chat must belong to the same discuss channel.'
                ) % (
                    message.discuss_channel_id.name,
                    message.discuss_channel_id.id,
                    message.discuss_channel_id.name,
                    message.discuss_channel_id.id,
                    message_channel.name,
                    message_channel.id
                ))

    # ============================================================
    # COMPUTED FIELDS - AUTO RELATIONSHIPS
    # ============================================================
    
    @api.depends('raw_payload')
    def _compute_content_type(self):
        """
        Auto-detect content type from raw_payload
        
        Uses WAHA payload structure to determine if message contains
        text, image, video, audio, document, sticker, or location.
        """
        for message in self:
            if not message.raw_payload:
                message.content_type = 'text'
                continue
            
            message.content_type = message._detect_content_type(message.raw_payload)
    
    @api.depends('raw_chat_id', 'wa_account_id')
    def _compute_discuss_channel_id(self):
        """
        Auto-compute channel relationship from raw_chat_id (lookup only)
        
        This is intentionally a pure lookup: it NEVER creates a channel.
        Channels are created explicitly by the callers (webhook, composer,
        factories) via discuss.channel.find_or_create_wa().
        """
        for message in self:
            if not message.raw_chat_id or not message.wa_account_id:
                message.discuss_channel_id = False
                continue
            
            # Search for existing channel (no auto-create)
            channel = self.env['discuss.channel'].search([
                ('is_whatsapp', '=', True),
                ('wa_chat_id', '=', message.raw_chat_id),
                ('whatsapp_account_id', '=', message.wa_account_id.id)
            ], limit=1)
            
            message.discuss_channel_id = channel or False
    
    @api.depends('raw_sender_lid', 'raw_sender_phone', 'wa_account_id', 'message_type')
    def _compute_waha_partner_id(self):
        """
        Auto-compute waha.partner relationship from raw_sender_lid or raw_sender_phone
        
        Search priority:
        1. By LID (most reliable)
        2. By phone number
        
        For inbound messages: waha_partner is the sender
        For outbound messages: waha_partner is the recipient
        """
        for message in self:
            _logger.info('Computing waha_partner for message %s: lid=%s, phone=%s, chat=%s', 
                        message.id, message.raw_sender_lid, message.raw_sender_phone, message.raw_chat_id)
            
            # Need at least one identifier
            if not (message.raw_sender_lid or message.raw_sender_phone) or not message.wa_account_id:
                _logger.warning('No identifiers for message %s', message.id)
                message.waha_partner_id = False
                continue
            
            # Skip if invalid phone number (when no LID)
            if not message.raw_sender_lid and message.raw_sender_phone in ['0', '']:
                _logger.warning('Skipping partner creation for invalid identifiers')
                message.waha_partner_id = False
                continue
            
            # Skip if this is a group ID (groups don't have partners)
            if message.raw_sender_phone and '@g.us' in str(message.raw_sender_phone):
                _logger.warning('Skipping partner for group phone: %s', message.raw_sender_phone)
                message.waha_partner_id = False
                continue
            
            if message.raw_chat_id and '@g.us' in str(message.raw_chat_id):
                # This is a group message - partner is the participant who sent it
                _logger.info('Group message detected, searching for participant partner')
            
            # 1. Try to find by LID first (most reliable)
            waha_partner = None
            if message.raw_sender_lid:
                waha_partner = self.env['waha.partner'].search([
                    ('lid', '=', message.raw_sender_lid),
                    ('wa_account_id', '=', message.wa_account_id.id)
                ], limit=1)
                
                if waha_partner:
                    _logger.info('Found waha.partner by LID %s: %s', 
                               message.raw_sender_lid, waha_partner.id)
                    
                    # Update phone if missing and we have it
                    if message.raw_sender_phone and not waha_partner.phone_number:
                        _logger.info('Updating waha.partner %s with phone %s', 
                                   waha_partner.id, message.raw_sender_phone)
                        waha_partner.sudo().write({'phone_number': message.raw_sender_phone})
                    
                    message.waha_partner_id = waha_partner
                    continue
                else:
                    _logger.info('No waha.partner found by LID %s', message.raw_sender_lid)
            
            # 2. Try to find by phone number
            if message.raw_sender_phone:
                waha_partner = self.env['waha.partner'].search([
                    ('phone_number', '=', message.raw_sender_phone),
                    ('wa_account_id', '=', message.wa_account_id.id)
                ], limit=1)
                
                if waha_partner:
                    _logger.info('Found waha.partner by phone %s: %s', 
                               message.raw_sender_phone, waha_partner.id)
                    
                    # Update LID if missing and we have it
                    if message.raw_sender_lid and not waha_partner.lid:
                        _logger.info('Updating waha.partner %s with LID %s', 
                                   waha_partner.id, message.raw_sender_lid)
                        waha_partner.sudo().write({'lid': message.raw_sender_lid})
                    
                    message.waha_partner_id = waha_partner
                    continue
                else:
                    _logger.info('No waha.partner found by phone %s', message.raw_sender_phone)
            
            # 3. Not found - Auto-create waha.partner
            _logger.info('Auto-creating waha.partner (LID=%s, phone=%s)', 
                        message.raw_sender_lid, message.raw_sender_phone)
            
            # In groups, skip looking up the missing LID/phone before searching.
            # If the contact has to be created, WAHA is queried anyway.
            auto_enrich = '@g.us' not in str(message.raw_chat_id)
            
            waha_partner = self.env['waha.partner'].find_or_create_by_lid_or_phone(
                lid=message.raw_sender_lid,
                phone=message.raw_sender_phone,
                wa_account=message.wa_account_id,
                auto_enrich=auto_enrich
            )
            
            if waha_partner:
                _logger.info('Created/found waha.partner: %s', waha_partner.id)
                message.waha_partner_id = waha_partner
            else:
                _logger.warning('Failed to create waha.partner for LID=%s, phone=%s', 
                              message.raw_sender_lid, message.raw_sender_phone)
                message.waha_partner_id = False
    
    @api.depends('discuss_channel_id', 'waha_partner_id', 'body', 'wa_timestamp', 'message_type', 'reply_to_message_id')
    def _compute_mail_message_id(self):
        """
        Auto-compute discuss message relationship
        
        Posts the message in the Discuss channel, or links the one that is
        already there, if:
        - discuss_channel_id and waha_partner_id exist
        - No mail_message_id exists yet
        - It is inbound, or the context has allow_outbound_discuss_sync (sent
          from the phone, or imported). What is written in Odoo is already
          linked, except drafts of the composer, which are not posted.
        
        The post uses skip_whatsapp_send, so it is not sent back to WhatsApp.
        """
        for message in self:
            # Skip if already has mail_message_id (ORM cache check)
            if message.mail_message_id:
                _logger.debug('Message %s already has mail_message_id: %s', message.id, message.mail_message_id.id)
                continue

            # Guard against multiple compute triggers within the same transaction.
            # discuss_channel_id and waha_partner_id are also computed fields, so Odoo can
            # fire this compute once per dependency that resolves. By the time the
            # second trigger runs, mail_message_id may already be written in DB even
            # though the ORM cache still shows False. Read directly from DB.
            if message.id:
                self.env.cr.execute(
                    'SELECT mail_message_id FROM waha_message WHERE id = %s',
                    (message.id,)
                )
                row = self.env.cr.fetchone()
                if row and row[0]:
                    _logger.debug('Message %s already has mail_message_id in DB: %s — skipping', message.id, row[0])
                    message.mail_message_id = row[0]
                    continue

            # Outbound messages posted from Odoo Discuss must already be linked
            # to the mail.message created by message_post(). If they are not,
            # do not auto-create a new Discuss message: using the recipient as
            # author would make it look like the contact sent our own text back.
            allow_outbound_discuss_sync = self.env.context.get('allow_outbound_discuss_sync')
            if message.message_type == 'outbound' and not allow_outbound_discuss_sync:
                _logger.warning(
                    'Outbound waha.message %s has no linked mail_message_id; '
                    'skipping auto-create to avoid duplicate Discuss messages',
                    message.id,
                )
                message.mail_message_id = False
                continue
            
            _logger.info('Processing message %s for discuss message creation (channel=%s, waha_partner=%s)', 
                        message.id, 
                        message.discuss_channel_id.id if message.discuss_channel_id else None,
                        message.waha_partner_id.id if message.waha_partner_id else None)
            
            # Need channel and waha_partner to create discuss message
            if not message.discuss_channel_id or not message.waha_partner_id:
                _logger.warning('Message %s missing channel or waha_partner: channel=%s, waha_partner=%s', 
                              message.id, 
                              bool(message.discuss_channel_id), 
                              bool(message.waha_partner_id))
                message.mail_message_id = False
                continue
            
            discuss_channel = message.discuss_channel_id
            
            _logger.info('Using chat channel: %s (id=%s, type=%s)', 
                        discuss_channel.name, 
                        discuss_channel.id,
                        discuss_channel.channel_type)
            
            # Auto-create discuss message
            _logger.info(
                'Auto-creating discuss message for waha.message %s in channel %s',
                message.id, discuss_channel.name
            )
            
            try:
                # Clean HTML from body
                body_clean = re.sub(r'<[^>]+>', '', message.body or '').strip()

                # Ensure we have a valid partner for author_id
                if not message.waha_partner_id or not message.waha_partner_id.partner_id:
                    _logger.warning('No waha_partner_id or partner_id for message %s, cannot create discuss message', message.id)
                    message.mail_message_id = False
                    continue

                if message.message_type == 'outbound':
                    author_partner = (
                        message.wa_account_id.account_partner_id
                        or message.wa_account_id.notify_user_ids[:1].partner_id
                        or self.env.user.partner_id
                    )
                else:
                    author_partner = message.waha_partner_id.partner_id

                # Before creating, check if a matching mail.message already exists
                # in the channel (guards against duplicate triggers / resyncs).
                # Skip for phone-sent messages (source='app'/'web'/'mobile') —
                # those are always new messages and should never match old posts.
                waha_webhook_source = self.env.context.get('waha_webhook_source', '')
                is_phone_source = waha_webhook_source and waha_webhook_source != 'api'
                if not is_phone_source:
                    existing_mail = message._find_existing_discuss_mail_message()
                    if existing_mail:
                        _logger.info(
                            'Found existing discuss message %s for waha.message %s — linking instead of creating',
                            existing_mail.id, message.id,
                        )
                        message.mail_message_id = existing_mail
                        continue

                # Prepare post params
                post_params = {
                    'body': body_clean,
                    'message_type': 'comment',
                    'subtype_xmlid': 'mail.mt_comment',
                    'author_id': author_partner.id,
                }
                _logger.info('Author partner for discuss message: %s', post_params['author_id'])

                # Resolve WhatsApp @mentions to Odoo partner IDs so that:
                # - Discuss highlights the mention visually
                # - "Solo menciones" notification preference fires for those users
                mentioned_ids = (message.raw_payload or {}).get('mentionedIds', [])
                if mentioned_ids:
                    mention_partner_ids = message._resolve_wa_mentions_to_partner_ids(mentioned_ids)
                    if mention_partner_ids:
                        post_params['partner_ids'] = mention_partner_ids
                        _logger.info(
                            'Resolved %d WhatsApp mention(s) to partner IDs: %s',
                            len(mention_partner_ids), mention_partner_ids,
                        )

                if message.wa_timestamp:
                    post_params['date'] = message.wa_timestamp

                # Add parent_id if this is a reply.  Do not force-create
                # missing outbound parents: that duplicates Discuss messages.
                if message.reply_to_message_id:
                    _logger.info('Message %s is reply to message %s', message.id, message.reply_to_message_id.id)
                    parent_mail_message = message._resolve_reply_parent_mail_message()
                    if parent_mail_message:
                        post_params['parent_id'] = parent_mail_message.id
                        _logger.info('Setting parent_id=%s for reply in Discuss', post_params['parent_id'])
                    else:
                        _logger.warning('Cannot set parent_id: parent message %s has no resolvable mail_message_id', message.reply_to_message_id.id)

                _logger.info('message_post params: %s', post_params)

                # Create message (with flag to prevent recursion)
                _logger.info('Calling message_post on channel %s (type=%s)', discuss_channel.id, discuss_channel.channel_type)
                discuss_msg = discuss_channel.with_context(
                    skip_whatsapp_send=True
                ).message_post(**post_params)

                _logger.info('message_post returned: %s', discuss_msg.id if discuss_msg else None)

                message.mail_message_id = discuss_msg

                _logger.info(
                    'Created discuss message %s for waha.message %s',
                    discuss_msg.id, message.id,
                )
            except Exception as e:
                _logger.exception(
                    'Failed to auto-create discuss message for waha.message %s: %s',
                    message.id, str(e)
                )
                import traceback
                _logger.error('Full traceback: %s', traceback.format_exc())
                message.mail_message_id = False
    
    def _clean_discuss_body(self, body):
        """Return a plain-text value comparable with mail.message.body."""
        self.ensure_one()
        return html.unescape(re.sub(r'<[^>]+>', '', body or '').strip())

    def _expected_discuss_author_partner(self):
        """Return the partner that should author this message in Discuss."""
        self.ensure_one()
        if self.message_type == 'outbound':
            return (
                self.wa_account_id.account_partner_id
                or self.wa_account_id.notify_user_ids[:1].partner_id
                or self.env.user.partner_id
            )
        return self.waha_partner_id.partner_id if self.waha_partner_id else self.env['res.partner']

    def _find_existing_discuss_mail_message(self):
        """Find a unique existing Discuss mail.message for this WAHA message.

        This is intentionally lookup-only: it never creates a Discuss message.
        Used to:
        - Repair historical outbound records whose mail_message_id was not linked.
        - Avoid posting again a message that is already in the channel (resync).

        The search is intentionally strict:
        - Only matches within a 30-second window of the WhatsApp timestamp.
        - Never matches a mail.message already linked to another waha.message.
        """
        self.ensure_one()
        channel = self.discuss_channel_id
        if not channel:
            return self.env['mail.message']

        compare_date = self.wa_timestamp or self.sent_date
        if not compare_date:
            return self.env['mail.message']

        base_domain = [
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', channel.id),
            ('message_type', '=', 'comment'),
        ]
        expected_body = self._clean_discuss_body(self.body)

        def _matching_candidates(domain):
            candidates = self.env['mail.message'].sudo().search(domain, order='date desc, id desc', limit=200)
            if expected_body:
                candidates = candidates.filtered(lambda m: self._clean_discuss_body(m.body) == expected_body)
            # Always apply the time window — without it a single-match result
            # would be returned even if it is hours old (false positive).
            candidates = candidates.filtered(
                lambda m: m.date and abs((m.date - compare_date).total_seconds()) <= 30
            )
            return candidates

        expected_author = self._expected_discuss_author_partner()
        author_domain = list(base_domain)
        if expected_author:
            author_domain.append(('author_id', '=', expected_author.id))
        candidates = _matching_candidates(author_domain)

        # Historical unlinked outbound messages may have been authored by the
        # actual posting user, not the account notification user. If the strict
        # author match finds nothing, fall back to a channel/body match.
        if not candidates:
            candidates = _matching_candidates(base_domain)

        # Exclude candidates already claimed by another waha.message to avoid
        # linking two waha.messages to the same Discuss post.
        if candidates:
            already_linked = self.env['waha.message'].sudo().search([
                ('mail_message_id', 'in', candidates.ids),
                ('id', '!=', self.id),
            ]).mapped('mail_message_id').ids
            candidates = candidates.filtered(lambda m: m.id not in already_linked)

        if len(candidates) == 1:
            _logger.info('Resolved existing Discuss mail.message %s for waha.message %s', candidates.id, self.id)
            return candidates

        if len(candidates) > 1:
            _logger.warning(
                'Ambiguous Discuss mail.message match for waha.message %s in channel %s; leaving unlinked',
                self.id, channel.id,
            )
        return self.env['mail.message']

    def _resolve_reply_parent_mail_message(self):
        """Resolve the mail.message to use as parent_id for this reply."""
        self.ensure_one()
        parent = self.reply_to_message_id
        if not parent:
            return self.env['mail.message']
        if parent.mail_message_id:
            return parent.mail_message_id

        parent_mail_message = parent._find_existing_discuss_mail_message()
        if parent_mail_message:
            parent.sudo().write({'mail_message_id': parent_mail_message.id})
            return parent_mail_message
        return self.env['mail.message']

    def _backfill_missing_mail_message_id(self):
        """Safely link existing Discuss messages to missing WAHA records.

        Only unique matches are linked; ambiguous candidates are logged and left
        untouched to avoid corrupting reply threading.
        """
        repaired = self.env['waha.message']
        for message in self.filtered(lambda m: not m.mail_message_id):
            mail_message = message._find_existing_discuss_mail_message()
            if mail_message:
                message.sudo().write({'mail_message_id': mail_message.id})
                repaired |= message
        return repaired

    @api.depends('discuss_channel_id', 'waha_partner_id', 'state', 'body', 'wa_account_id')
    def _compute_msg_uid(self):
        """Queue outgoing messages; the id is written once WAHA answers."""
        for message in self:
            message.msg_uid = message.msg_uid
        self.filtered(lambda m: m._can_be_sent())._send_after_commit()

    def _can_be_sent(self):
        self.ensure_one()
        return bool(
            self.id
            and self.message_type == 'outbound'
            and self.state == 'outgoing'
            and not self.msg_uid
            # Never re-send messages that came in from a physical device
            and not self.sent_from_device
            and self.discuss_channel_id
            and self.wa_account_id.active
            and self.wa_account_id.status == 'connected'
        )

    def _send_after_commit(self):
        """Send once the current transaction is committed.

        Calling WAHA inside the transaction is not safe: if it fails later
        (two users or a webhook touching the same channel is enough), Odoo runs
        it again and the customer gets the message twice. After the commit
        there is nothing left to repeat.
        """
        dbname = self.env.cr.dbname
        context = dict(self.env.context)
        for message_id in self.ids:
            self.env.cr.postcommit.add(
                partial(self._send_with_new_cursor, dbname, message_id, context)
            )

    @staticmethod
    def _send_with_new_cursor(dbname, message_id, context):
        try:
            with Registry(dbname).cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, context)
                env['waha.message'].browse(message_id)._send_to_waha()
        except Exception:
            # The message is already saved: do not fail the user's request.
            _logger.exception('Could not send waha.message %s', message_id)

    def _send_to_waha(self):
        """Send this message, once, and store the result.

        After calling WAHA only this row is written, and it is locked, so the
        transaction cannot fail and forget that the message was sent.
        """
        self.ensure_one()
        self.env.cr.execute(
            "SELECT id FROM waha_message WHERE id = %s AND state = 'outgoing' FOR UPDATE SKIP LOCKED",
            (self.id,),
        )
        if not self.env.cr.fetchone() or not self._can_be_sent():
            return
        self.wa_account_id._lock_for_send()

        all_uids = []
        try:
            self._call_waha(WahaApi(self.wa_account_id), all_uids)
        except Exception as e:
            error_msg = str(e)
            _logger.error('Failed to send message %s: %s', self.id, error_msg)
            if 'No LID for user' in error_msg or 'not found' in error_msg.lower():
                failure_type = 'contact_not_found'
            elif 'Invalid session' in error_msg or 'not connected' in error_msg.lower():
                failure_type = 'account'
            else:
                failure_type = 'unknown'
            vals = {
                'state': 'error',
                'failure_type': failure_type,
                'failure_reason': error_msg,
            }
        else:
            # Without id WAHA accepted it anyway: it is sent.
            vals = {
                'state': 'sent',
                'msg_uid': all_uids[0] if all_uids else False,
                'sent_date': fields.Datetime.now(),
            }
        # Every id, so the webhook recognises the echoes of attachments 2..N
        # (also of those sent before one failed).
        if len(all_uids) > 1 or (all_uids and vals['state'] == 'error'):
            vals['attachment_msg_uids'] = all_uids
        try:
            with self.env.cr.savepoint():
                self.write(vals)
        except IntegrityError:
            # Another record has this id. Never lose that the message was sent.
            _logger.error('waha.message %s: id already recorded', self.id)
            vals['msg_uid'] = False
            self.write(vals)
        self._push_delivery_state()

    def _call_waha(self, api_client, all_uids):
        """Call WAHA, adding to ``all_uids`` the id of each message sent."""
        self.ensure_one()
        chat_wa_id = self.discuss_channel_id.wa_chat_id
        body_clean = _html_to_whatsapp(self.body)
        # Sort ascending by id so attachments are sent in the order they
        # were uploaded, not reversed (ir.attachment default is id desc).
        attachments = self.attachment_ids.sorted(key=lambda a: a.id)

        if not attachments:
            if not body_clean:
                raise UserError(_('The message has no text or attachments'))
            results = [lambda: api_client.send_text(chat_wa_id, body_clean, self.reply_to_msg_uid)]
        else:
            results = [
                partial(
                    self._call_waha_attachment, api_client, chat_wa_id, attachment,
                    # Caption and reply_to only on the first.
                    body_clean if index == 0 else None,
                    self.reply_to_msg_uid if index == 0 else None,
                )
                for index, attachment in enumerate(attachments)
            ]
        for call in results:
            result = call()
            if result and result.get('id'):
                all_uids.append(result['id'])
            else:
                _logger.warning('WAHA returned no id for message %s', self.id)

    def _call_waha_attachment(self, api_client, chat_wa_id, attachment, caption, reply_to):
        mime = attachment.mimetype or ''
        raw = attachment.datas
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        if mime.startswith('image/'):
            return api_client.send_image(
                chat_wa_id, raw, caption=caption, filename=attachment.name, reply_to=reply_to)
        if mime.startswith('video/'):
            return api_client.send_video(chat_wa_id, raw, caption=caption, reply_to=reply_to)
        if mime.startswith('audio/'):
            return api_client.send_voice(chat_wa_id, raw, convert=True, reply_to=reply_to)
        return api_client.send_file(
            chat_wa_id, raw, attachment.name, mime, caption=caption, reply_to=reply_to)

    def _push_delivery_state(self):
        """Refresh the status icon in the open Discuss windows."""
        for message in self:
            if message.mail_message_id and message.discuss_channel_id:
                store = Store(bus_channel=message.discuss_channel_id)
                store.add_records_fields(
                    message.mail_message_id, {'waha_delivery_state': message.state})
                store.bus_send()

    @api.model
    def _cron_flag_unconfirmed(self):
        """Show as failed what stayed as outgoing (server stopped while sending,
        account not connected). It is not sent again by itself, because it is
        not known whether WAHA got it: the user decides with Retry."""
        messages = self.search([
            ('message_type', '=', 'outbound'),
            ('state', '=', 'outgoing'),
            ('write_date', '<', fields.Datetime.now() - timedelta(minutes=15)),
        ])
        if messages:
            messages.write({
                'state': 'error',
                'failure_type': 'unknown',
                'failure_reason': _('The delivery was not confirmed. Check WhatsApp before retrying.'),
            })
            messages._push_delivery_state()

    # ============================================================
    # HELPER METHODS
    # ============================================================

    def _resolve_wa_mentions_to_partner_ids(self, mentioned_ids):
        """Resolve a list of WhatsApp mention IDs to res.partner IDs.

        Each entry in `mentioned_ids` is a full WAHA id such as
        ``"11932090237110@lid"`` or ``"5491234567890@c.us"``.
        Lookup order mirrors _resolve_mentions() in the webhook controller:
        1. By LID (most reliable)
        2. By phone number

        Returns a plain list of res.partner IDs (no duplicates).
        """
        self.ensure_one()
        WahaPartner = self.env['waha.partner'].sudo()
        partner_ids = []
        seen = set()
        for raw_id in (mentioned_ids or []):
            if not raw_id:
                continue
            parts = raw_id.split('@')
            numeric = parts[0]
            suffix = parts[1] if len(parts) > 1 else ''
            wp = None
            # Try LID lookup for @lid entries AND for bare numeric IDs (no suffix).
            # WAHA sometimes omits the @lid suffix in mentionedIds.
            if suffix in ('lid', ''):
                wp = WahaPartner.search([
                    ('lid', '=', numeric),
                    ('wa_account_id', '=', self.wa_account_id.id),
                ], limit=1)
            if not wp:
                wp = WahaPartner.search([
                    ('phone_number', '=', numeric),
                    ('wa_account_id', '=', self.wa_account_id.id),
                ], limit=1)
            if wp and wp.partner_id and wp.partner_id.id not in seen:
                seen.add(wp.partner_id.id)
                partner_ids.append(wp.partner_id.id)
                _logger.info(
                    'Resolved WA mention %s → partner %s (%s)',
                    raw_id, wp.partner_id.id, wp.partner_id.name,
                )
            else:
                _logger.info('Could not resolve WA mention %s to a known partner', raw_id)
        return partner_ids

    def create_discuss_message(self, discuss_channel=None, author_partner=None):
        """
        Recompute mail_message_id. Not called by this module: create() already
        does it.
        
        Args:
            discuss_channel: Optional, ignored. Always uses discuss_channel_id
            author_partner: Optional, for compatibility (not used)
            
        Returns:
            mail.message record (from mail_message_id)
        """
        self.ensure_one()
        
        # Validate channel if provided - must match the message's channel
        if discuss_channel and self.discuss_channel_id:
            if discuss_channel.id != self.discuss_channel_id.id:
                raise ValidationError(_(
                    'Cannot create message in channel "%s" (ID: %s). '
                    'Messages from chat "%s" must be in channel "%s" (ID: %s).'
                ) % (
                    discuss_channel.name,
                    discuss_channel.id,
                    self.discuss_channel_id.wa_chat_id,
                    self.discuss_channel_id.name,
                    self.discuss_channel_id.id
                ))
        
        # Force recomputation of mail_message_id (uses the message's channel)
        self._compute_mail_message_id()
        
        return self.mail_message_id

    # ============================================================
    # MEDIA ATTACHMENTS
    # ============================================================
    
    def process_payload_media(self):
        """
        Public method to process media from raw_payload
        
        Should be called after message creation when raw_payload contains media.
        Automatically detects content type and creates attachments.
        
        Returns:
            list: IDs of created attachments
        """
        self.ensure_one()
        
        if not self.raw_payload:
            _logger.warning('No raw_payload to process media from')
            return []
        
        # Auto-detect content type from payload
        detected_type = self._detect_content_type(self.raw_payload)
        
        # Skip if no media
        if detected_type == 'text':
            return []
        
        # Process media
        attachment_ids = self._process_media_from_payload(self.raw_payload, detected_type)
        
        # Notify the discuss channel about new attachments
        if attachment_ids and self.mail_message_id:
            self._notify_discuss_attachments()
        
        return attachment_ids
    
    def _process_media_from_payload(self, payload, content_type):
        """
        Download and attach media from WAHA payload
        
        Downloads media.url, the same way for every type. It keeps two
        attachments: one in the waha.message and one in the Discuss message,
        so it needs mail_message_id.
        
        Args:
            payload: WAHA payload with media info
            content_type: Type of media (image, video, etc.)
            
        Returns:
            list: IDs of created attachments
        """
        self.ensure_one()
        
        if not self.mail_message_id:
            _logger.warning('No mail_message_id to attach media to (waha.message=%s)', self.id)
            return []
        
        media = payload.get('media', {})
        if not media:
            _logger.warning('No media in payload for %s', content_type)
            return []
        
        # Get media URL
        media_url = media.get('url')
        if not media_url:
            _logger.warning('No media URL in payload for %s', content_type)
            return []
        
        # Normalize the mimetype (strip parameters like '; codecs=opus') so Odoo's
        # web player and the extension inference work reliably for every engine.
        mimetype = (
            self._normalize_mimetype(media.get('mimetype'))
            or self._normalize_mimetype(payload.get('mimetype'))
            or self._get_default_mimetype(content_type)
        )
        filename = media.get('filename') or self._get_default_filename(content_type, mimetype)
        
        # Download media from URL
        try:
            # Fix localhost URLs
            if 'localhost' in media_url or '127.0.0.1' in media_url:
                media_url = media_url.replace(
                    'http://localhost:3000',
                    self.wa_account_id.waha_url.rstrip('/')
                )
            
            # Download with authentication
            headers = {}
            if self.wa_account_id.api_key:
                headers['X-Api-Key'] = self.wa_account_id.api_key
            
            _logger.info('Downloading %s from URL: %s', content_type, media_url)
            timeout = 60 if content_type in ('video', 'document') else 30
            
            import requests
            response = requests.get(media_url, headers=headers, timeout=timeout)
            response.raise_for_status()
            media_binary = response.content
            
            _logger.info('Downloaded %s: %d bytes, mimetype=%s', content_type, len(media_binary), mimetype)
            
        except Exception as e:
            _logger.error('Failed to download %s from URL: %s', content_type, str(e))
            return []
        
        # Transcode problematic audio formats (ogg/opus/amr/aac) to MP3 so the
        # Discuss player works in every browser (Safari can't play OGG/Opus).
        # The mail.message attachment gets the MP3; waha.message keeps the
        # original binary as a faithful record.
        transcoded_binary = None
        transcoded_mimetype = None
        transcoded_filename = None
        if content_type == 'audio' and self._should_transcode_audio(mimetype):
            transcoded_binary = self._transcode_audio_to_mp3(media_binary)
            if transcoded_binary:
                transcoded_mimetype = 'audio/mpeg'
                transcoded_filename = re.sub(r'\.[^.]+$', '', filename) + '.mp3'
                _logger.info('Transcoded audio to MP3: %s -> %s (%d bytes)',
                             filename, transcoded_filename, len(transcoded_binary))
        
        # Create attachments
        if media_binary:
            try:
                import base64
                
                _logger.info('Creating attachment: name=%s, mimetype=%s, size=%d bytes', 
                            filename, mimetype, len(media_binary))
                
                # Create attachment linked to waha.message (for our records)
                attachment_waha = self.env['ir.attachment'].sudo().create({
                    'name': filename,
                    'type': 'binary',
                    'datas': base64.b64encode(media_binary),
                    'mimetype': mimetype,
                    'res_model': 'waha.message',
                    'res_id': self.id,
                })
                
                _logger.info('Attachment created for waha.message: id=%s', attachment_waha.id)
                
                # Create a COPY for mail.message (for Discuss UI).
                # If the audio was transcoded, the mail.message attachment is the
                # MP3 version (playable everywhere), while waha.message above keeps
                # the original binary.
                if self.mail_message_id:
                    attachment_mail = self.env['ir.attachment'].sudo().create({
                        'name': transcoded_filename or filename,
                        'type': 'binary',
                        'datas': base64.b64encode(transcoded_binary if transcoded_binary is not None else media_binary),
                        'mimetype': transcoded_mimetype or mimetype,
                        'res_model': 'mail.message',
                        'res_id': self.mail_message_id.id,
                    })
                    _logger.info('Attachment created for mail.message: id=%s', attachment_mail.id)
                    
                    # Link attachment to mail.message
                    self.mail_message_id.sudo().write({
                        'attachment_ids': [(4, attachment_mail.id)]
                    })
                    _logger.info('Attachment %s linked to mail.message.attachment_ids', attachment_mail.id)
                    
                    return [attachment_waha.id, attachment_mail.id]
                
                return [attachment_waha.id]
                
            except Exception as e:
                _logger.error('Failed to create attachment: %s', str(e), exc_info=True)
                return []
        
        return []
    
    def _get_default_mimetype(self, content_type):
        """Get default mimetype for content type"""
        defaults = {
            'image': 'image/jpeg',
            'video': 'video/mp4',
            'audio': 'audio/ogg',
            'document': 'application/pdf',
            'sticker': 'image/webp',
        }
        return defaults.get(content_type, 'application/octet-stream')
    
    def _detect_content_type(self, payload):
        """Detect content type from a WAHA payload.

        WAHA engines expose the media type differently:
        - WEBJS/WPP: ``payload.type`` or ``_data.type`` (e.g. ``'ptt'``).
        - NOWEB: no ``type`` field at all (neither top-level nor in ``_data``,
          which holds the raw Baileys WAMessage). The only reliable signals
          are ``media.mimetype`` and the Baileys content key in
          ``_data.message`` (``audioMessage``, ``imageMessage``, ...).

        Resolution order: explicit type -> mimetype -> Baileys content key.
        Voice notes can also arrive as a document carrying an audio mimetype,
        so the mimetype wins over the content key in that case.
        """
        if payload.get('location'):
            return 'location'

        if not payload.get('hasMedia'):
            return 'text'

        # 1. Explicit type from WEBJS/WPP-style engines (payload.type / _data.type)
        msg_type = payload.get('type')
        if not msg_type:
            _data = payload.get('_data', {})
            msg_type = _data.get('type', '')

        type_mapping = {
            'image': 'image',
            'video': 'video',
            'audio': 'audio',
            'document': 'document',
            'sticker': 'sticker',
            'ptt': 'audio',  # Push-to-talk voice message
        }
        if msg_type in type_mapping:
            return type_mapping[msg_type]

        # 2. NOWEB: classify from the media mimetype. WAHA exposes it in
        #    media.mimetype (and sometimes top-level mimetype/mimeType).
        media = payload.get('media') or {}
        mimetype = (
            media.get('mimetype')
            or payload.get('mimetype')
            or payload.get('mimeType')
            or ''
        )
        mime_content_type = self._content_type_from_mimetype(mimetype)
        if mime_content_type:
            return mime_content_type

        # 3. NOWEB fallback: Baileys content key inside _data.message
        message_content = (payload.get('_data') or {}).get('message') or {}
        if isinstance(message_content, dict):
            key_mapping = {
                'imageMessage': 'image',
                'videoMessage': 'video',
                'audioMessage': 'audio',
                'stickerMessage': 'sticker',
                'documentMessage': 'document',
                'documentWithCaptionMessage': 'document',
            }
            for key in message_content:
                if key in key_mapping:
                    return key_mapping[key]

        # Unknown media type - keep a sane default
        return 'document'

    @staticmethod
    def _normalize_mimetype(mimetype):
        """Normalize a mimetype, stripping parameters (e.g. 'audio/ogg; codecs=opus')."""
        if not mimetype:
            return ''
        return str(mimetype).split(';')[0].strip().lower()

    @classmethod
    def _content_type_from_mimetype(cls, mimetype):
        """Map a normalized mimetype to a waha content_type, or '' if unknown."""
        normalized = cls._normalize_mimetype(mimetype)
        mime_mapping = {
            'image/jpeg': 'image',
            'image/jpg': 'image',
            'image/png': 'image',
            'image/gif': 'image',
            'image/webp': 'image',  # WhatsApp stickers also use image/webp
            'video/mp4': 'video',
            'video/3gpp': 'video',
            'video/webm': 'video',
            'audio/ogg': 'audio',
            'audio/opus': 'audio',
            'audio/mpeg': 'audio',
            'audio/mp3': 'audio',
            'audio/mp4': 'audio',
            'audio/x-m4a': 'audio',
            'audio/aac': 'audio',
            'audio/wav': 'audio',
            'audio/amr': 'audio',
            'application/pdf': 'document',
            'application/msword': 'document',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'document',
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'document',
            'text/plain': 'document',
        }
        return mime_mapping.get(normalized, '')

    @classmethod
    def _should_transcode_audio(cls, mimetype):
        """Whether the given audio mimetype needs transcoding to play everywhere.

        WhatsApp voice notes arrive as OGG/Opus, which Safari cannot play in
        <audio>. AMR and raw AAC have the same browser support gap, so they are
        converted to MP3. MP3, M4A/AAC and WAV are already universally playable.
        """
        normalized = cls._normalize_mimetype(mimetype)
        return normalized in {'audio/ogg', 'audio/opus', 'audio/amr', 'audio/aac'}

    @staticmethod
    def _transcode_audio_to_mp3(media_binary, timeout=60):
        """Transcode audio bytes to MP3 using ffmpeg.

        Returns MP3 bytes on success, or None if ffmpeg is missing or the
        conversion fails (callers fall back to the original binary).
        """
        import shutil
        import subprocess
        import tempfile

        if not shutil.which('ffmpeg'):
            _logger.warning('ffmpeg not found - keeping original audio')
            return None

        tmp_in_path = None
        tmp_out_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix='.audio', delete=False) as tmp_in, \
                    tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as tmp_out:
                tmp_in_path = tmp_in.name
                tmp_out_path = tmp_out.name
                tmp_in.write(media_binary)

            cmd = [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                '-i', tmp_in_path,
                '-vn', '-codec:a', 'libmp3lame', '-q:a', '5',
                '-f', 'mp3', tmp_out_path,
            ]
            subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
            with open(tmp_out_path, 'rb') as f:
                return f.read()
        except Exception as e:
            _logger.warning('Failed to transcode audio to MP3: %s', str(e))
            return None
        finally:
            for path in (tmp_in_path, tmp_out_path):
                if path:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

    def _get_default_filename(self, content_type, mimetype=None):
        """Get default filename for content type based on mimetype"""
        # Try to infer extension from the normalized mimetype
        normalized_mime = self._normalize_mimetype(mimetype)
        if normalized_mime:
            ext_mapping = {
                'image/jpeg': '.jpg',
                'image/jpg': '.jpg',
                'image/png': '.png',
                'image/gif': '.gif',
                'image/webp': '.webp',
                'video/mp4': '.mp4',
                'video/3gpp': '.3gp',
                'video/webm': '.webm',
                'audio/ogg': '.ogg',
                'audio/opus': '.opus',
                'audio/mpeg': '.mp3',
                'audio/mp3': '.mp3',
                'audio/mp4': '.m4a',
                'audio/x-m4a': '.m4a',
                'audio/aac': '.aac',
                'audio/wav': '.wav',
                'audio/amr': '.amr',
                'application/pdf': '.pdf',
                'application/msword': '.doc',
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
                'text/plain': '.txt',
            }
            ext = ext_mapping.get(normalized_mime)
            if ext:
                return f'{content_type}{ext}'
        
        # Fallback to defaults
        defaults = {
            'image': 'image.jpg',
            'video': 'video.mp4',
            'audio': 'audio.ogg',
            'document': 'document.pdf',
            'sticker': 'sticker.webp',
        }
        return defaults.get(content_type, 'file.bin')
    
    def _notify_discuss_attachments(self):
        """
        Notify Discuss channel about new attachments
        
        This triggers a real-time update in the Odoo Discuss UI
        so users don't need to refresh the page to see new attachments.
        """
        self.ensure_one()
        
        if not self.mail_message_id or not self.discuss_channel_id:
            return
        
        try:
            # Get the discuss channel
            channel = self.discuss_channel_id
            
            # Notify channel members about the message update
            # This will trigger the frontend to refresh the message and show attachments
            channel._notify_thread(self.mail_message_id)
            
            _logger.info('Notified Discuss channel %s about new attachments for message %s', 
                        channel.id, self.mail_message_id.id)
        except Exception as e:
            _logger.warning('Failed to notify Discuss about attachments: %s', str(e))

    # ============================================================
    # SEND MESSAGE (OUTBOUND)
    # ============================================================
    
    @api.model
    def send_message(self, channel, partner, body, reply_to=None, attachments=None, mail_message_id=None):
        """
        Create an outbound message, sent after the commit.
        
        Not called by this module: Discuss uses mail_thread.message_post and the
        composer creates the waha.message. Without mail_message_id the message
        is not shown in Discuss.
        
        Args:
            channel: discuss.channel record (WhatsApp channel)
            partner: res.partner (recipient)
            body: Message text
            reply_to: waha.message to reply to (optional)
            attachments: ir.attachment records (optional)
            mail_message_id: mail.message ID to link (optional)
            
        Returns:
            waha.message record
        """
        # Find phone number from partner
        waha_partner = self.env['waha.partner'].search([
            ('partner_id', '=', partner.id),
            ('wa_account_id', '=', channel.whatsapp_account_id.id)
        ], limit=1)
        
        sender_phone = waha_partner.phone_number if waha_partner else partner.phone
        if sender_phone:
            sender_phone = sender_phone.replace('+', '').replace(' ', '').replace('-', '')
        
        # Create waha.message record
        vals = {
            'wa_account_id': channel.whatsapp_account_id.id,
            'discuss_channel_id': channel.id,
            'message_type': 'outbound',
            'content_type': 'document' if attachments else 'text',
            'state': 'outgoing',
            'body': body,
            'raw_chat_id': channel.wa_chat_id,
            'raw_sender_phone': sender_phone,
        }
        
        # Link to existing mail.message if provided
        if mail_message_id:
            vals['mail_message_id'] = mail_message_id
        
        if reply_to:
            vals['reply_to_message_id'] = reply_to.id
            vals['reply_to_msg_uid'] = reply_to.msg_uid
        
        message = self.create(vals)
        _logger.info('Created outbound message: %s', message.id)
        
        # Link attachments
        if attachments:
            attachments.write({
                'res_model': 'waha.message',
                'res_id': message.id,
            })
        
        return message
    
    # ============================================================
    # STATUS UPDATES
    # ============================================================
    
    def update_status_from_webhook(self, status_data):
        """
        Update message status from WAHA status webhook
        
        Args:
            status_data: Status webhook payload with 'ack' field
        """
        self.ensure_one()
        
        if self.message_type != 'outbound':
            return

        # -1 error, 0 pending, 1 server, 2 device, 3 read, 4 played
        ack = status_data.get('ack')
        new_state = {
            -1: 'error',
            1: 'sent',
            2: 'delivered',
            3: 'read',
            4: 'read',
        }.get(ack)

        # Acks may arrive late or repeated: never go back.
        order = ['outgoing', 'sent', 'delivered', 'read']
        if new_state == 'error':
            advance = self.state in ('outgoing', 'sent')
        elif new_state:
            advance = self.state not in order or order.index(new_state) > order.index(self.state)
        else:
            advance = False

        if advance:
            previous_state = self.state
            vals = {'state': new_state}
            
            if new_state == 'sent' and not self.sent_date:
                vals['sent_date'] = fields.Datetime.now()
            elif new_state == 'delivered' and not self.delivered_date:
                vals['delivered_date'] = fields.Datetime.now()
            elif new_state == 'read' and not self.read_date:
                vals['read_date'] = fields.Datetime.now()
            
            self.write(vals)
            self._push_delivery_state()
            _logger.info('Updated message %s status: %s → %s', self.id, previous_state, new_state)

    # ============================================================
    # ACTIONS
    # ============================================================
    
    def action_retry_send(self):
        """Queue failed messages again.

        The customer gets a repeated message if WAHA had accepted the first
        one: when the delivery was not confirmed, check WhatsApp first.
        """
        for message in self:
            if message.state != 'error' or message.message_type != 'outbound':
                continue
            
            _logger.info('Retrying send for message %s', message.id)
            
            # Clear the error (but keep mail_message_id to prevent duplicates).
            # Going back to outgoing without id queues it again.
            message.write({
                'state': 'outgoing',
                'failure_type': False,
                'failure_reason': False,
                'msg_uid': False,
                'attachment_msg_uids': False,
            })

    def action_view_discuss_message(self):
        """Open linked discuss message"""
        self.ensure_one()
        
        if not self.mail_message_id:
            raise UserError(_('No linked discuss message'))
        
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mail.message',
            'res_id': self.mail_message_id.id,
            'view_mode': 'form',
            'target': 'current',
        }
    
    def action_view_chat(self):
        """Open the WhatsApp discuss channel"""
        self.ensure_one()
        
        if not self.discuss_channel_id:
            raise UserError(_('No linked channel'))
        
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'discuss.channel',
            'res_id': self.discuss_channel_id.id,
            'view_mode': 'form',
            'target': 'current',
        }
